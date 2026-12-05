"""All-or-nothing edits to a schematic.

The thing that stops an agent being allowed near a real design is not that it
might make a bad change. Designers make bad changes all day and undo them.
It is that an agent can make *half* a change: size one side of a differential
pair, lose the link, and leave a circuit that is silently wrong in a way no
schematic review will catch.

So edits are grouped. A transaction snapshots the devices it is about to
touch, applies each change with a verified readback, and if any of them fails
to land, puts every applied change back the way it was. What the designer
reviews afterwards is a before/after table, not a transcript.

This is deliberately modest in scope: parameter values on existing instances.
It does not create, delete or rewire anything, because an automatic revert of
a rewire is not something to be trusted.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .ciw import SkillApi
from .errors import PolicyViolation, VVError
from .guard import Guard
from .journal import Journal
from .topology import Circuit
from .verify import compare


@dataclass
class Change:
    instance: str
    param: str
    to_value: str
    from_value: str | None = None
    status: str = "staged"      # staged | applied | failed | reverted | revert_failed
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "instance": self.instance, "parameter": self.param,
            "from": self.from_value, "to": self.to_value,
            "status": self.status, **({"detail": self.detail} if self.detail else {}),
        }


@dataclass
class DesignTransaction:
    """A set of parameter changes that land together or not at all."""

    api: SkillApi
    guard: Guard
    journal: Journal
    lib: str
    cell: str
    view: str = "schematic"
    changes: list[Change] = field(default_factory=list)
    baseline: dict[str, dict[str, str]] = field(default_factory=dict)
    circuit: Circuit | None = None
    state: str = "new"          # new | open | committed | reverted | failed
    started: float = 0.0

    # -- lifecycle --------------------------------------------------------
    def begin(self) -> dict:
        """Snapshot the cell before touching it."""
        self.guard.vet_write_lib(self.lib)
        result = self.api.get_schematic(self.lib, self.cell, self.view)
        full = self.api.ciw.read_all_pages(result)
        if not full.ok:
            raise VVError(
                f"cannot open a transaction on {self.lib}/{self.cell}: the "
                f"schematic read came back {full.status}"
            )
        if not full.exact:
            raise VVError(
                "the baseline was read via OCR, which is not exact. A "
                "transaction has to be able to put things back character for "
                "character, so this is refused. Calibrate the pixel channel."
            )
        self.circuit = Circuit.from_netlist(full.lines)
        self.baseline = {
            name: dict(device.params)
            for name, device in self.circuit.devices.items()
        }
        self.state = "open"
        self.started = time.monotonic()
        self.journal.record("tx_begin", lib=self.lib, cell=self.cell,
                            devices=len(self.baseline))
        return {
            "state": self.state,
            "cell": f"{self.lib}/{self.cell}/{self.view}",
            "devices_snapshotted": len(self.baseline),
            "note": "stage changes, then commit. Nothing has been written yet.",
        }

    def stage(self, instance: str, param: str, value: str) -> dict:
        """Queue one parameter change. Nothing is written."""
        if self.state != "open":
            raise VVError(f"transaction is {self.state}, not open")
        if self.circuit is None or instance not in self.circuit.devices:
            known = ", ".join(sorted(self.baseline)[:12])
            raise VVError(
                f"{instance!r} is not an instance in {self.lib}/{self.cell}. "
                f"Known instances include: {known}"
            )
        current = self.baseline.get(instance, {}).get(param)
        if current is None:
            raise VVError(
                f"{instance} has no parameter {param!r} in the snapshot, so it "
                "could not be put back if the change failed. Use get_instance "
                "to see what it does have."
            )
        change = Change(instance=instance, param=param, to_value=str(value),
                        from_value=current)
        self.changes.append(change)
        return change.as_dict()

    # -- the risky bit ----------------------------------------------------
    def commit(self, *, confirm: bool = False, revert_on_failure: bool = True) -> dict:
        """Apply every staged change, or none of them."""
        if self.state != "open":
            raise VVError(f"transaction is {self.state}, not open")
        if not self.changes:
            raise VVError("nothing staged")
        self.guard.vet_confirm(
            confirm,
            f"committing {len(self.changes)} change(s) to {self.lib}/{self.cell}",
        )

        applied: list[Change] = []
        failure: str | None = None
        for change in self.changes:
            try:
                result = self.api.set_param(
                    self.lib, self.cell, change.instance, change.param,
                    change.to_value, self.view, confirm=True,
                )
            except VVError as exc:
                change.status, change.detail = "failed", str(exc)
                failure = f"{change.instance}.{change.param}: {exc}"
                break
            check = result.verification
            if check is None or not check.ok:
                change.status = "failed"
                change.detail = (check.detail if check else "no verification")
                failure = (
                    f"{change.instance}.{change.param} did not take the value "
                    f"asked for ({change.detail})"
                )
                break
            change.status = "applied"
            change.detail = check.status
            applied.append(change)

        if failure is None:
            self.state = "committed"
            self.journal.record("tx_commit", lib=self.lib, cell=self.cell,
                                changes=[c.as_dict() for c in self.changes])
            save = self.api.check_and_save(self.lib, self.cell, self.view,
                                           confirm=True)
            return {
                "state": self.state,
                "applied": [c.as_dict() for c in self.changes],
                "check_and_save": save.lines,
                "seconds": round(time.monotonic() - self.started, 1),
                "note": "every change verified against the database",
            }

        # Something did not land. Put back whatever did.
        self.state = "failed"
        rollback: list[dict] = []
        if revert_on_failure and applied:
            rollback = self._revert(applied)
        self.journal.record("tx_failed", lib=self.lib, cell=self.cell,
                            failure=failure, rollback=rollback)
        unreverted = [r for r in rollback if r["status"] != "reverted"]
        return {
            "state": self.state,
            "failure": failure,
            "changes": [c.as_dict() for c in self.changes],
            "rolled_back": rollback,
            "clean": not unreverted,
            "note": (
                "the cell is back to its starting state"
                if not unreverted else
                "WARNING: some changes could NOT be put back. The cell is in a "
                "mixed state and needs a person to look at it. The entries with "
                "status revert_failed say which."
            ),
        }

    def revert(self, *, confirm: bool = False) -> dict:
        """Undo a committed transaction."""
        if self.state not in ("committed", "failed"):
            raise VVError(f"nothing to revert: transaction is {self.state}")
        self.guard.vet_confirm(confirm, f"reverting {self.lib}/{self.cell}")
        applied = [c for c in self.changes if c.status == "applied"]
        rollback = self._revert(applied)
        self.state = "reverted"
        self.journal.record("tx_revert", lib=self.lib, cell=self.cell,
                            rollback=rollback)
        return {"state": self.state, "rolled_back": rollback,
                "clean": all(r["status"] == "reverted" for r in rollback)}

    def _revert(self, applied: list[Change]) -> list[dict]:
        out: list[dict] = []
        for change in reversed(applied):
            if change.from_value is None:
                change.status = "revert_failed"
                change.detail = "no recorded original value"
                out.append(change.as_dict())
                continue
            try:
                result = self.api.set_param(
                    self.lib, self.cell, change.instance, change.param,
                    change.from_value, self.view, confirm=True,
                )
                check = result.verification
                if check is not None and check.ok:
                    change.status, change.detail = "reverted", ""
                else:
                    change.status = "revert_failed"
                    change.detail = check.detail if check else "unverified"
            except VVError as exc:
                change.status, change.detail = "revert_failed", str(exc)
            out.append(change.as_dict())
        return out

    # -- review -----------------------------------------------------------
    def diff(self) -> dict:
        """A before/after table for a human to read."""
        rows = [c.as_dict() for c in self.changes]
        for row in rows:
            check = compare(row["to"], row["from"])
            row["is_change"] = check.status not in ("verified", "normalised")
        return {
            "cell": f"{self.lib}/{self.cell}/{self.view}",
            "state": self.state,
            "rows": rows,
            "real_changes": sum(1 for r in rows if r["is_change"]),
            "no_ops": sum(1 for r in rows if not r["is_change"]),
        }


class TransactionStore:
    """The open transactions in this session, by name."""

    def __init__(self) -> None:
        self._items: dict[str, DesignTransaction] = {}

    def open(self, name: str, transaction: DesignTransaction) -> None:
        if name in self._items and self._items[name].state == "open":
            raise PolicyViolation(
                f"a transaction named {name!r} is already open on "
                f"{self._items[name].lib}/{self._items[name].cell}. Commit or "
                "revert it before starting another."
            )
        self._items[name] = transaction

    def get(self, name: str) -> DesignTransaction:
        if name not in self._items:
            known = ", ".join(sorted(self._items)) or "none"
            raise VVError(f"no transaction named {name!r}; open ones: {known}")
        return self._items[name]

    def list(self) -> dict:
        return {
            name: {"cell": f"{t.lib}/{t.cell}", "state": t.state,
                   "staged": len(t.changes)}
            for name, t in self._items.items()
        }
