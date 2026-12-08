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

With agent.il 1.5.0 a commit is one call (ag_txCommit; one round trip over the
SKILL relay, even when a long plan goes in parts): Virtuoso refuses it, writing
nothing, if any value is not what the snapshot holds (someone changed it since)
or the cellview has unsaved changes; otherwise it sets every value, reads every
one back once all callbacks have run, and saves once, or puts every value back.
Every value it reports is checked again here. An older agent.il, a value a plan
cannot carry, or transactions.one_trip = false takes the path of a write and a
re-read per change, then a save.

Before either, a plan that would leave a differential pair mismatched, where it
matches now, is refused unless allow_unmatched says it is meant.
"""

from __future__ import annotations

import dataclasses
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .ciw import NotRun, SkillApi, SkillResult, safe_name, skill_string
from .errors import PolicyViolation, VVError
from .guard import Guard
from .journal import Journal
from .topology import Circuit, compare_geometry
from .verify import compare

#: What a value may hold to travel in a one-trip plan: printable ASCII with no
#: space (it separates a change's fields), ";" (it separates changes), quote or
#: backslash (the plan travels as a SKILL string).
PLAN_VALUE = re.compile(r'^[\x21\x23-\x3a\x3c-\x5b\x5d-\x7e]+$')
#: The most plan text in one call, inside ciw.MAX_EXPR_CHARS with room for the
#: call around it.
PLAN_CHARS = 1200
ROW = re.compile(r"^(?P<kind>[CR]) (?P<inst>\S+) (?P<param>\S+) (?P<before>\S+) "
                 r"(?P<asked>\S+) (?P<verdict>ok|differs|dryrun) (?P<got>.*)$")


def plan_calls(lib: str, cell: str, view: str, changes: list[tuple[str, str, str, str]], *,
               fail_last: bool = False, part_chars: int = PLAN_CHARS) -> list[str]:
    """The calls that commit CHANGES (instance, parameter, value, before) to
    LIB/CELL/VIEW in one go: ag_txPlan for every part of the plan but the
    last, then ag_txCommit with the last part and how many changes there are.
    Every value must match PLAN_VALUE. FAIL_LAST is for skill_selftest: the
    last value counts as not taken, so every value is put back."""
    for inst, param, value, before in changes:
        safe_name(inst, "instance")
        safe_name(param, "parameter")
        for text in (value, before):
            if not PLAN_VALUE.match(text):
                raise VVError(f"{inst}.{param}: {text!r} cannot travel in a plan")
    items = [" ".join(change) for change in changes]
    parts: list[str] = []
    current = ""
    for item in items:
        if current and len(current) + 1 + len(item) > part_chars:
            parts.append(current)
            current = item
        else:
            current = f"{current};{item}" if current else item
    parts.append(current)
    pid = secrets.token_hex(4)
    calls = [f"ag_txPlan({skill_string(pid)} {skill_string(part)})" for part in parts[:-1]]
    calls.append(
        f"ag_txCommit({skill_string(pid)} {skill_string(lib)} {skill_string(cell)} "
        f"{skill_string(view)} {len(items)} {skill_string(parts[-1])}"
        + (" t" if fail_last else "") + ")")
    return calls


def plan_rows(result: SkillResult) -> list[dict]:
    """The value lines of ag_txCommit's answer: kind (C, the values set; R,
    the values put back), inst, param, before, asked, verdict, got."""
    return [match.groupdict() for match in map(ROW.match, result.lines) if match]


@dataclass
class Change:
    instance: str
    param: str
    to_value: str
    from_value: str | None = None
    status: str = "staged"      # staged | applied | failed | reverted | revert_failed
    detail: str = ""
    #: The value Virtuoso held once the commit ran, as it printed it.
    readback: str | None = None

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
    #: How the snapshot is read: the schematic mirror's read (lib, cell, view,
    #: fresh=...), or None to read it straight from Virtuoso.
    read: Callable[..., SkillResult] | None = None
    #: Commit in one call where agent.il can (transactions.one_trip).
    one_trip: bool = True

    # -- lifecycle --------------------------------------------------------
    def begin(self) -> dict:
        """Snapshot the cell before touching it."""
        self.guard.vet_write_lib(self.lib)
        if self.read is not None:
            # Through the mirror, checked against Virtuoso first: from its copy
            # when that is unchanged, so an unchanged cell is not sent again.
            full = self.read(self.lib, self.cell, self.view, fresh=True)
        else:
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
        for n, staged in enumerate(self.changes):
            if (staged.instance, staged.param) == (instance, param):
                # Staged again: the newer value replaces the older one.
                self.changes[n] = change
                return change.as_dict()
        self.changes.append(change)
        return change.as_dict()

    # -- the risky bit ----------------------------------------------------
    def commit(self, *, confirm: bool = False, revert_on_failure: bool = True,
               allow_unmatched: bool = False) -> dict:
        """Apply every staged change, or none of them."""
        if self.state != "open":
            raise VVError(f"transaction is {self.state}, not open")
        if not self.changes:
            raise VVError("nothing staged")
        unmatched = self.matching()
        if unmatched and not allow_unmatched:
            pairs = "; ".join(
                f"{' and '.join(u['devices'])} ({', '.join(u['mismatched_parameters'])})"
                for u in unmatched)
            raise PolicyViolation(
                f"this plan would leave a differential pair mismatched that matches now: "
                f"{pairs}. Stage the same change on the other device too, or pass "
                "allow_unmatched=true if the mismatch is meant (an offset trim, say). "
                "Nothing was written.")
        self.guard.vet_confirm(
            confirm,
            f"committing {len(self.changes)} change(s) to {self.lib}/{self.cell}",
        )
        why_not = self.one_trip_off(revert_on_failure=revert_on_failure)
        if why_not is None:
            out = self._commit_one_trip()
            if out is not None:
                return out
            why_not = getattr(self.api, "one_trip_missing", None) or "agent.il has no ag_txCommit"
        out = self._commit_each(revert_on_failure)
        out["how"] = "per_change"
        out["one_trip_off"] = why_not
        return out

    # -- one call --------------------------------------------------------------
    def one_trip_off(self, *, revert_on_failure: bool = True) -> str | None:
        """Why this commit cannot go in one call, or None."""
        if not self.one_trip:
            return "transactions.one_trip is false"
        missing = getattr(self.api, "one_trip_missing", None)
        if missing:
            return missing
        gate = getattr(self.api.ciw, "gate", None)
        broken = getattr(gate, "broken", None) or {}
        for name in ("ag_txCommit", "ag_txPlan"):
            if name in broken:
                why = "; ".join(broken[name].get("why", [])) or "its check failed"
                return f"the compatibility record for this Virtuoso refuses {name}: {why}"
        if not revert_on_failure:
            return ("revert_on_failure=false leaves applied changes in place, which only "
                    "the per-change path does")
        for change in self.changes:
            for value in (change.to_value, change.from_value or ""):
                if not PLAN_VALUE.match(value):
                    return (f"{change.instance}.{change.param}: the value {value!r} holds a "
                            "space, ';', a quote, a backslash or a character that is not "
                            "printable ASCII, which a one-call plan cannot carry")
        return None

    def _plan_calls(self, changes: list[tuple[str, str, str, str]],
                    fail_last: bool = False) -> list[str]:
        return plan_calls(self.lib, self.cell, self.view, changes, fail_last=fail_last)

    def _send(self, calls: list[str]) -> SkillResult | None:
        """Send a plan's calls; the commit's answer, read whole. None when this
        agent.il has no ag_txCommit (nothing was written)."""
        ciw = self.api.ciw
        try:
            if len(calls) == 1:
                result = ciw.run(calls[0], timeout_s=300.0)
            else:
                items = ciw.run_many(calls, timeout_s=300.0)
                result = items[-1]
                if isinstance(result, NotRun):
                    raise VVError(f"the commit was not sent, so nothing was written: {result}")
                if isinstance(result, VVError):
                    raise result
            if result.page == 1 and result.pages > 1:
                # A typed answer longer than a page (run_many reads its own whole).
                result = ciw.read_all_pages(result, limit=40)
        except PolicyViolation:
            raise
        except VVError as exc:
            if exc.code == "skill_unsupported":
                self.api.one_trip_missing = f"the compatibility gate refuses it: {exc}"
                return None
            exc.args = (f"{exc}\n\nThe transaction is still open. Committing it again is "
                        "safe: if this commit did land, Virtuoso refuses the second as STALE "
                        "and shows the values it holds now, and writes nothing.",)
            raise
        head = result.lines[0] if result.lines else ""
        if result.status == "ERRPOLICY":
            raise PolicyViolation(f"Virtuoso refused the commit: {result.text}")
        if not head.startswith("TX ") and ("undefined function" in result.text
                                           or head.startswith("SKILL error")):
            self.api.one_trip_missing = (
                "the loaded agent.il has no ag_txCommit (older than 1.5.0): "
                + result.text[:200].replace("\n", " "))
            return None
        if not head.startswith("TX "):
            raise VVError(f"ag_txCommit answered {result.status}: {result.text[:400]}")
        return result

    def _commit_one_trip(self) -> dict | None:
        plan = [(c.instance, c.param, c.to_value, c.from_value or "") for c in self.changes]
        calls = self._plan_calls(plan)
        result = self._send(calls)
        if result is None:
            return None
        rows = self._rows(result)
        head = result.lines[0]
        extra = {"how": "one_trip", "calls": len(calls), "via": result.source,
                 "pages": result.pages}
        if head.startswith("TX REFUSED"):
            return self._refused(result, extra)
        if head.startswith("TX DRYRUN"):
            return {"state": self.state, "dry_run": True,
                    "would_apply": [r for r in rows if r["kind"] == "C"],
                    "note": "dry run: nothing was written", **extra}
        by_key = {(c.instance, c.param): c for c in self.changes}
        if head.startswith("TX COMMITTED"):
            doubts = []
            for row in rows:
                change = by_key.get((row["inst"], row["param"]))
                if change is None:
                    continue
                change.readback = row["got"]
                check = compare(change.to_value, row["got"])
                change.status = "applied" if check.ok else "failed"
                change.detail = check.status if check.ok else check.detail
                if not check.ok:
                    doubts.append(f"{change.instance}.{change.param}: {check.detail}")
            if doubts:
                return self._undo_doubted(doubts, extra)
            self.state = "committed"
            self.journal.record("tx_commit", lib=self.lib, cell=self.cell, how="one_trip",
                                changes=[c.as_dict() for c in self.changes])
            return {
                "state": self.state,
                "applied": [c.as_dict() for c in self.changes],
                "check_and_save": [line for line in result.lines[1:] if not ROW.match(line)],
                "seconds": round(time.monotonic() - self.started, 1),
                "note": ("every change verified against the database in one call: each "
                         "value read back once every callback had run, then one save"),
                **extra,
            }
        # TX ROLLEDBACK: every value was put back, and saved if all are back.
        return self._rolled_back(result, rows, extra)

    @staticmethod
    def _rows(result: SkillResult) -> list[dict]:
        return plan_rows(result)

    def _landed(self, reasons: list[str]) -> dict[tuple[str, str], str] | None:
        """The values a refusal shows, when they say this very plan is in place
        already (a retry after a commit whose answer was lost): every reason a
        STALE line whose value now is the one asked for, and every change
        without one a change to the value it had. None otherwise."""
        now: dict[tuple[str, str], str] = {}
        for line in reasons:
            parts = line.split(" ")
            if len(parts) != 5 or parts[0] != "STALE":
                return None
            now[(parts[1], parts[2])] = parts[4]
        if not now:
            return None
        found: dict[tuple[str, str], str] = {}
        for change in self.changes:
            key = (change.instance, change.param)
            value = now.pop(key, None)
            if value is None:
                if not compare(change.to_value, change.from_value).ok:
                    return None
                value = change.from_value or ""
            elif not compare(change.to_value, value).ok:
                return None
            found[key] = value
        return None if now else found

    def _refused(self, result: SkillResult, extra: dict) -> dict:
        reasons = result.lines[1:]
        landed = self._landed(reasons)
        if landed is not None:
            for change in self.changes:
                change.readback = landed[(change.instance, change.param)]
                change.status, change.detail = "applied", "landed earlier"
            self.state = "committed"
            self.journal.record("tx_commit", lib=self.lib, cell=self.cell, how="one_trip",
                                landed_earlier=True,
                                changes=[c.as_dict() for c in self.changes])
            return {"state": self.state, "written": False,
                    "applied": [c.as_dict() for c in self.changes], "clean": True,
                    "note": ("nothing was written now: every value already holds what this "
                             "transaction asked for, so the earlier commit, whose answer was "
                             "lost, landed (Virtuoso saves before it answers)"), **extra}
        stale = [line for line in reasons if line.startswith("STALE ")]
        unsaved = any(line.startswith("UNSAVED") for line in reasons)
        missing = any(line.startswith("MISSING") for line in reasons)
        if stale or any(line.startswith("BAD ") for line in reasons):
            # The snapshot no longer describes the cell: begin again.
            self.state = "failed"
            note = ("nothing was written. The cell changed since tx_begin (STALE lines: "
                    "instance, parameter, the value then, the value now); begin a new "
                    "transaction on it.")
        else:
            note = ("nothing was written; the transaction is still open. "
                    + ("Save or discard the edits open in Virtuoso, then commit again."
                       if unsaved else
                       "A part of the plan went missing on the way; commit again."
                       if missing else "Commit again once that is fixed."))
        self.journal.record("tx_refused", lib=self.lib, cell=self.cell, reasons=reasons)
        return {"state": self.state, "written": False, "refused": reasons,
                "stale": [dict(zip(("instance", "parameter", "then", "now"),
                                   line.split(" ", 4)[1:])) for line in stale],
                "clean": True, "note": note, **extra}

    def _rolled_back(self, result: SkillResult, rows: list[dict], extra: dict) -> dict:
        by_key = {(c.instance, c.param): c for c in self.changes}
        why = next((line[4:] for line in result.lines if line.startswith("why ")), "")
        failure = why
        for row in rows:
            change = by_key.get((row["inst"], row["param"]))
            if change is None:
                continue
            if row["kind"] == "C":
                change.readback = row["got"]
                if row["verdict"] == "differs":
                    change.detail = f"asked {row['asked']}, read back {row['got']}"
                    if failure == why:
                        failure = (f"{change.instance}.{change.param} did not take the value "
                                   f"asked for ({change.detail})")
            else:
                back = row["verdict"] == "ok" and compare(row["before"], row["got"]).ok
                change.status = "reverted" if back else "revert_failed"
                if not back:
                    change.detail = f"put back as {row['got']}, not {row['before']}"
        mixed = result.status != "OK" or any(c.status == "revert_failed" for c in self.changes)
        unsaved = any(line == "dbSave FAILED" for line in result.lines)
        self.state = "failed"
        self.journal.record("tx_failed", lib=self.lib, cell=self.cell, how="one_trip",
                            failure=failure, rollback=[c.as_dict() for c in self.changes])
        if mixed:
            note = ("WARNING: some values could NOT be put back. Nothing was saved, so the "
                    "files on disk still hold the cell as it began, but the cellview open "
                    "in Virtuoso does not: it needs a person. Close it without saving, or "
                    "set the values with status revert_failed by hand.")
        elif unsaved:
            note = ("every value is back, but the cell could not be saved, so it shows "
                    "as changed in Virtuoso; the files on disk hold it as it began")
        else:
            note = "the cell is back to its starting state (saved once, unchanged)"
        return {"state": self.state, "failure": failure,
                "changes": [c.as_dict() for c in self.changes],
                "rolled_back": [c.as_dict() for c in self.changes],
                "clean": not mixed, "note": note, **extra}

    def _undo_doubted(self, doubts: list[str], extra: dict) -> dict:
        """Virtuoso's check accepted every value and saved, but this one does
        not accept one of them: put every value back, in one more call."""
        plan = [(c.instance, c.param, c.from_value or "", c.readback or "")
                for c in self.changes]
        clean = False
        detail = ""
        if all(PLAN_VALUE.match(text) for _, _, back, current in plan
               for text in (back, current)):
            try:
                result = self._send(self._plan_calls(plan))
                head = result.lines[0] if result is not None and result.lines else ""
                clean = head.startswith("TX COMMITTED")
                detail = head or "this agent.il has no ag_txCommit"
            except VVError as exc:
                detail = str(exc).split("\n")[0]
        for change in self.changes:
            change.status = "reverted" if clean else "revert_failed"
        self.state = "failed"
        self.journal.record("tx_failed", lib=self.lib, cell=self.cell, how="one_trip",
                            failure="; ".join(doubts), rollback=[c.as_dict() for c in self.changes])
        return {"state": self.state,
                "failure": ("Virtuoso's check accepted every value but this one did not: "
                            + "; ".join(doubts)),
                "changes": [c.as_dict() for c in self.changes],
                "rolled_back": [c.as_dict() for c in self.changes],
                "clean": clean,
                "note": ("every value was put back in a second call" if clean else
                         "WARNING: the values could not be put back (" + (detail or
                         "a value a plan cannot carry") + "); the cell needs a person"),
                **extra}

    # -- a call per change -------------------------------------------------------
    def _commit_each(self, revert_on_failure: bool) -> dict:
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
        if applied and self.one_trip_off() is None and all(
                c.readback is not None and PLAN_VALUE.match(c.readback) for c in applied):
            out = self._revert_one_trip(applied)
            if out is not None:
                return out
        rollback = self._revert(applied)
        self.state = "reverted"
        self.journal.record("tx_revert", lib=self.lib, cell=self.cell,
                            rollback=rollback)
        return {"state": self.state, "rolled_back": rollback,
                "clean": all(r["status"] == "reverted" for r in rollback)}

    def _revert_one_trip(self, applied: list[Change]) -> dict | None:
        """Put the committed values back in one call; refused (nothing written)
        if any of them changed since the commit."""
        plan = [(c.instance, c.param, c.from_value or "", c.readback or "") for c in applied]
        calls = self._plan_calls(plan)
        result = self._send(calls)
        if result is None:
            return None
        head = result.lines[0]
        extra = {"how": "one_trip", "calls": len(calls)}
        if head.startswith("TX COMMITTED"):
            for change in applied:
                change.status, change.detail = "reverted", ""
            self.state = "reverted"
            self.journal.record("tx_revert", lib=self.lib, cell=self.cell, how="one_trip",
                                rollback=[c.as_dict() for c in applied])
            return {"state": self.state, "rolled_back": [c.as_dict() for c in applied],
                    "clean": True, **extra}
        if head.startswith("TX DRYRUN"):
            return {"state": self.state, "dry_run": True, "rolled_back": [],
                    "would_put_back": [r for r in self._rows(result) if r["kind"] == "C"],
                    "clean": True, "note": "dry run: nothing was written", **extra}
        reasons = result.lines[1:]
        if head.startswith("TX REFUSED"):
            why = ("a value changed since the commit (STALE lines: instance, parameter, "
                   "the value committed, the value now), so putting the old ones back "
                   "could undo someone else's edit"
                   if any(line.startswith("STALE ") for line in reasons) else
                   "the cellview has unsaved changes; save or discard them, then revert "
                   "again" if any(line.startswith("UNSAVED") for line in reasons) else
                   "; ".join(reasons))
            return {"state": self.state, "rolled_back": [], "clean": True,
                    "refused": reasons, "note": "nothing was put back: " + why, **extra}
        # TX ROLLEDBACK: a value would not go back, so every one was returned
        # to what the commit had set (MIXED, status ERR, if even that failed).
        mixed = result.status != "OK"
        self.journal.record("tx_revert_failed", lib=self.lib, cell=self.cell,
                            how="one_trip", mixed=mixed, lines=reasons)
        return {"state": self.state, "rolled_back": [], "clean": not mixed,
                "lines": reasons,
                "note": ("WARNING: a value would not go back, and not every value could be "
                         "returned to what the commit set either. Nothing was saved; the "
                         "cellview open in Virtuoso needs a person." if mixed else
                         "nothing was put back: a value would not take its old value, so "
                         "every one was left as committed"), **extra}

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
        out = {
            "cell": f"{self.lib}/{self.cell}/{self.view}",
            "state": self.state,
            "rows": rows,
            "real_changes": sum(1 for r in rows if r["is_change"]),
            "no_ops": sum(1 for r in rows if not r["is_change"]),
        }
        unmatched = self.matching()
        if unmatched:
            out["unmatched"] = unmatched
            out["warning"] = ("this plan leaves a differential pair mismatched that matches "
                              "now; tx_commit refuses it unless allow_unmatched=true")
        return out

    def matching(self) -> list[dict]:
        """Differential pairs that match in the snapshot and would not once
        the staged values land."""
        if self.circuit is None or not self.changes:
            return []
        staged: dict[str, dict[str, str]] = {}
        for change in self.changes:
            staged.setdefault(change.instance, {})[change.param] = change.to_value

        def after(name: str):
            device = self.circuit.devices[name]
            if name not in staged:
                return device
            return dataclasses.replace(device, params={**device.params, **staged[name]})

        # A pair is two devices' connections, which a plan does not change,
        # so the pairs are found once, and only a matched pair with a staged
        # device is compared again with the staged values.
        out = []
        for pair in self.circuit.differential_pairs():
            if not pair.matched or (pair.left not in staged and pair.right not in staged):
                continue
            mismatch = compare_geometry(after(pair.left), after(pair.right))
            if mismatch:
                out.append({"devices": [pair.left, pair.right],
                            "mismatched_parameters": mismatch})
        return out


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
