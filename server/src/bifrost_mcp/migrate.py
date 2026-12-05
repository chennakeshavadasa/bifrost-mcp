"""Node migration: run the designer's porting flow, and check what it did.

Most companies that port designs between nodes already have scripts for it,
written over years against their own PDKs and their own conventions. Those
scripts are not the problem worth solving, and replacing them would be a
bad trade: a new porting tool has to earn trust that the existing one already
has.

What is missing is what happens *around* the port. A script maps devices from
one kit to another and then stops. Nobody checks that the circuit that came
out is the circuit that went in -- that every device survived, that a
differential pair is still a matched pair, that a 1:4 mirror is still 1:4 and
not 1:3.97 after somebody's nearest-available-width rounding.

So this runs **their** script and verifies the result:

1. fingerprint the source: devices, parameters, pairs, mirrors and ratios
2. run the registered hook, whatever it is, with the arguments it expects
3. fingerprint the target the same way
4. report what carried over, what did not, and what has to be re-verified

The last point is the one that matters. A port is not finished when the
schematic exists on the new node; it is finished when it has been verified
there, and the verification ledger starts empty again because none of the
old evidence applies to a different process.

The hook is a command template with named placeholders. Nothing is assumed
about what it is -- a shell script, a SKILL file, a Python entry point -- and
nothing is assumed about what it does. It is the designer's flow; this
observes it.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

#: Placeholders a hook template may use. Anything else is a typo, and a typo
#: that silently expands to nothing is how a script runs against the wrong
#: library.
PLACEHOLDERS = ("src_lib", "src_cell", "src_view", "dst_lib", "dst_cell",
                "dst_view", "src_pdk", "dst_pdk", "workdir")

_FIELD = re.compile(r"\{(\w+)\}")

#: How far a ratio may move before it stops being the ratio that was designed.
#: Device widths snap to a grid on a new node, and a mirror built as a ratio
#: of unit devices can come out as a ratio of nearly-unit devices.
RATIO_TOLERANCE = 0.02


class MigrationError(ValueError):
    """The hook or the plan is wrong in a way worth stopping for."""


@dataclass
class Hook:
    """A registered porting command, as a template."""

    name: str
    template: str
    description: str = ""
    needs_confirm: bool = True

    def fields(self) -> set[str]:
        return set(_FIELD.findall(self.template))

    def validate(self) -> None:
        unknown = self.fields() - set(PLACEHOLDERS)
        if unknown:
            raise MigrationError(
                f"hook {self.name!r} uses {sorted(unknown)}, which is not a "
                f"placeholder this tool fills. Known: {', '.join(PLACEHOLDERS)}. "
                "A placeholder that expands to nothing is how a script runs "
                "against the wrong library."
            )
        if not self.template.strip():
            raise MigrationError(f"hook {self.name!r} has an empty command")

    def render(self, **values: str) -> str:
        """Fill the template, quoting every value."""
        self.validate()
        missing = self.fields() - {k for k, v in values.items() if v}
        if missing:
            raise MigrationError(
                f"hook {self.name!r} needs {sorted(missing)}, which was not "
                "given. Ask the designer rather than guessing a library name."
            )
        return _FIELD.sub(
            lambda m: shlex.quote(str(values[m.group(1)])), self.template)

    def as_dict(self) -> dict:
        return {"name": self.name, "template": self.template,
                "description": self.description,
                "placeholders": sorted(self.fields())}


@dataclass
class Fingerprint:
    """What a circuit is, in terms that should survive a port."""

    devices: dict[str, dict] = field(default_factory=dict)
    pairs: list[tuple[str, str]] = field(default_factory=list)
    mirrors: list[dict] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.devices)


def fingerprint(circuit) -> Fingerprint:
    """Take the structural facts out of a Circuit.

    Reads the object rather than its summary(): summary reports a device
    *count*, so building this from the dict produced an empty fingerprint
    that compared equal to everything and reported every port as perfect.
    """
    devices = {}
    for dev in circuit.mos_devices():
        params = dict(getattr(dev, "params", {}) or {})
        entry = {k: params[k] for k in ("w", "l", "nf", "m") if k in params}
        model = getattr(dev, "model", None) or params.get("model")
        if model:
            entry["model"] = model
        devices[str(dev.name)] = entry

    pairs = [(str(pair.left), str(pair.right))
             for pair in circuit.differential_pairs()]

    # ratios is a mapping of output device to its ratio against the
    # reference, so it is compared per output rather than positionally --
    # a port that reorders the outputs must not read as a drifted ratio.
    mirrors = [{
        "reference": str(mirror.reference),
        "outputs": [str(o) for o in mirror.outputs],
        "ratios": dict(mirror.ratios or {}),
    } for mirror in circuit.current_mirrors()]
    return Fingerprint(devices=devices, pairs=pairs, mirrors=mirrors)


def ratios_match(before: dict, after: dict,
                 tolerance: float = RATIO_TOLERANCE) -> bool:
    """Compare mirror ratios per output device, not by position.

    A port may reorder the outputs; that is not a drifted ratio, and
    reporting it as one trains people to ignore the finding that matters.
    """
    if set(before) != set(after):
        return False
    for name, want in before.items():
        got = after[name]
        try:
            want, got = float(want), float(got)
        except (TypeError, ValueError):
            if str(want) != str(got):
                return False
            continue
        if want == 0:
            if got != 0:
                return False
            continue
        if abs(got - want) / abs(want) > tolerance:
            return False
    return True


def compare(before: Fingerprint, after: Fingerprint,
            tolerance: float = RATIO_TOLERANCE) -> dict:
    """What survived the port, and what did not.

    Device *sizes* are expected to change -- that is the point of porting.
    What is not expected to change is the structure: the same devices, pairs
    that are still pairs, mirrors with the ratios they were designed to have.
    """
    findings = []

    lost = sorted(set(before.devices) - set(after.devices))
    gained = sorted(set(after.devices) - set(before.devices))
    if lost:
        findings.append({
            "severity": "high", "kind": "devices_lost", "devices": lost,
            "detail": "the ported cell has fewer devices than the source. "
                      "A port that drops a device has changed the circuit, "
                      "not moved it.",
        })
    if gained:
        findings.append({
            "severity": "medium", "kind": "devices_added", "devices": gained,
            "detail": "the ported cell has devices the source did not. Often "
                      "correct -- a kit may need explicit bulk ties or "
                      "dummies -- but confirm it was intended.",
        })

    broken_pairs = []
    for left, right in before.pairs:
        if left not in after.devices or right not in after.devices:
            broken_pairs.append([left, right])
            continue
        a, b = after.devices[left], after.devices[right]
        if any(str(a.get(k)) != str(b.get(k)) for k in ("w", "l", "nf", "m")):
            broken_pairs.append([left, right])
    if broken_pairs:
        findings.append({
            "severity": "high", "kind": "pair_broken", "pairs": broken_pairs,
            "detail": "a differential pair whose halves no longer match. Any "
                      "difference between them becomes input-referred offset "
                      "directly, and a parameter dump will look unremarkable.",
        })

    before_mirrors = {str(m["reference"]): m for m in before.mirrors}
    for mirror in after.mirrors:
        ref = str(mirror.get("reference"))
        was = before_mirrors.get(ref)
        if was and not ratios_match(was.get("ratios", {}),
                                    mirror.get("ratios", {}), tolerance):
            findings.append({
                "severity": "high", "kind": "mirror_ratio_drifted",
                "reference": ref, "was": was.get("ratios"),
                "now": mirror.get("ratios"),
                "detail": f"the mirror ratio moved by more than "
                          f"{tolerance:.0%}. Widths snap to a grid on a new "
                          "node, and a ratio of unit devices can come back as "
                          "a ratio of nearly-unit devices, which matches far "
                          "worse than the number suggests.",
            })

    rank = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: rank.get(f["severity"], 9))
    return {
        "structure_held": not any(f["severity"] == "high" for f in findings),
        "devices_before": before.count,
        "devices_after": after.count,
        "findings": findings,
        "verdict": verdict(findings, before, after),
    }


def verdict(findings: list[dict], before: Fingerprint,
            after: Fingerprint) -> str:
    high = [f for f in findings if f["severity"] == "high"]
    if high:
        return (f"the structure did not survive: {len(high)} problem(s), "
                f"starting with {high[0]['kind'].replace('_', ' ')}. Do not "
                "size or simulate this until it is the same circuit.")
    if findings:
        return (f"the structure held; {len(findings)} thing(s) to confirm "
                "were intended.")
    return (f"the structure held: {after.count} devices, "
            f"{len(after.pairs)} pair(s), {len(after.mirrors)} mirror(s), "
            "ratios intact.")


def whats_next(target_block: str) -> list[str]:
    """What a port still needs, after the schematic exists on the new node.

    Stated explicitly because the schematic existing is the step that feels
    like finishing, and none of the old evidence transfers: a different
    process is a different circuit until it has been measured on that
    process.
    """
    return [
        ("characterise the new kit's devices: gmid_characterise on the target "
         f"models, then size {target_block} from that table rather than from "
         "the old widths"),
        ("check_operating_point: regions and gm/ID on the new process, which "
         "is where a port usually first goes wrong"),
        ("run the benches again against the same spec. The ledger for "
         f"{target_block} starts empty, and correctly so -- evidence from the "
         "old node says nothing about this one"),
        "corners and Monte Carlo on the new kit before anybody calls it ported",
    ]
