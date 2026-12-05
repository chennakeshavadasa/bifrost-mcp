"""Turning a goal into concrete device changes, with the trade-off stated.

An agent that can read a circuit and edit it still has to decide *what* to
change. Left to improvise, it tends to pick the parameter whose name matches
the request -- asked for gain, it widens something -- which is how you get a
circuit that is larger, slower and no better.

What this module does instead is apply first-order analog relationships to a
circuit that has already been recognised, and produce changes that are
executable: every proposal is a list of (instance, parameter, value) triples
that go straight into a transaction.

Two things it deliberately does not do. It does not claim precision: these are
textbook scalings, they are sublinear in a deep-submicron node, and every
proposal says so and says to simulate. And it does not choose for you: each one
names what gets worse, because in analog design nothing gets better alone.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .review import Finding
from .topology import Circuit, Device

#: What a goal is understood to mean.
GOALS = {
    "gain": "more low-frequency voltage gain",
    "bandwidth": "more unity-gain bandwidth or faster settling",
    "noise": "less input-referred noise, flicker in particular",
    "matching": "less input-referred offset and better ratio accuracy",
    "headroom": "more output swing, lower overdrive voltages",
    "power": "less current",
    "fix": "make the review findings go away",
}


def _format_si(value: float, unit: str = "") -> str:
    """Render a number the way a designer would type it."""
    if value == 0:
        return f"0{unit}"
    prefixes = ((1e-15, "f"), (1e-12, "p"), (1e-9, "n"), (1e-6, "u"),
                (1e-3, "m"), (1.0, ""), (1e3, "k"), (1e6, "meg"))
    magnitude = abs(value)
    chosen, suffix = 1.0, ""
    for scale, name in prefixes:
        if magnitude >= scale:
            chosen, suffix = scale, name
    scaled = value / chosen
    text = f"{scaled:.4g}"
    return f"{text}{suffix}{unit}"


@dataclass
class Proposal:
    goal: str
    kind: str
    rationale: str
    changes: list[tuple[str, str, str]] = field(default_factory=list)
    devices: list[str] = field(default_factory=list)
    expect: dict[str, str] = field(default_factory=dict)
    costs: str = ""
    confidence: str = "first-order estimate; simulate to confirm"

    def as_dict(self) -> dict:
        return {
            "goal": self.goal,
            "kind": self.kind,
            "devices": self.devices,
            "changes": [
                {"instance": i, "parameter": p, "value": v} for i, p, v in self.changes
            ],
            "rationale": self.rationale,
            "expected_effect": self.expect,
            "what_gets_worse": self.costs,
            "confidence": self.confidence,
        }


def _pair_and_mirror_devices(circuit: Circuit) -> tuple[list[Device], list[Device]]:
    pair_names: list[str] = []
    for pair in circuit.differential_pairs():
        pair_names += [pair.left, pair.right]
    mirror_names: list[str] = []
    for mirror in circuit.current_mirrors():
        mirror_names.append(mirror.reference)
        mirror_names += mirror.outputs
    devices = circuit.devices
    return (
        [devices[n] for n in dict.fromkeys(pair_names) if n in devices],
        [devices[n] for n in dict.fromkeys(mirror_names) if n in devices],
    )


def _scale_length(device: Device, factor: float, hold_gm: bool) -> list[tuple[str, str, str]]:
    """Lengthen a device, optionally scaling width to hold W/L."""
    changes: list[tuple[str, str, str]] = []
    if device.length:
        changes.append((device.name, "l", _format_si(device.length * factor)))
    if hold_gm and device.width:
        changes.append((device.name, "w", _format_si(device.width * factor)))
    return changes


def propose(
    circuit: Circuit,
    goal: str,
    *,
    factor: float = 2.0,
    findings: list[Finding] | None = None,
) -> list[Proposal]:
    """Concrete changes for a stated goal, most relevant first."""
    goal = goal.lower().strip()
    if goal not in GOALS:
        raise ValueError(
            f"unknown goal {goal!r}; known goals: {', '.join(sorted(GOALS))}"
        )
    pair, mirror = _pair_and_mirror_devices(circuit)
    if goal == "fix":
        return _fix_findings(circuit, findings or [])
    if goal == "gain":
        return _gain(circuit, pair, mirror, factor)
    if goal == "bandwidth":
        return _bandwidth(circuit, pair, mirror, factor)
    if goal == "noise":
        return _noise(circuit, pair, factor)
    if goal == "matching":
        return _matching(circuit, pair, mirror, factor)
    if goal == "headroom":
        return _headroom(circuit, pair, mirror, factor)
    return _power(circuit, mirror, factor)


# -- individual goals -------------------------------------------------------
def _gain(circuit, pair, mirror, factor) -> list[Proposal]:
    out: list[Proposal] = []
    targets = pair + [d for d in mirror if d not in pair]
    if targets:
        changes: list[tuple[str, str, str]] = []
        for device in targets:
            changes += _scale_length(device, factor, hold_gm=True)
        if changes:
            out.append(Proposal(
                goal="gain", kind="lengthen_at_constant_gm",
                devices=[d.name for d in targets],
                changes=changes,
                rationale=(
                    f"Gain is gm x ro. Output conductance falls roughly as 1/L, "
                    f"so {factor:g}x the length buys roughly {factor:g}x the "
                    "intrinsic gain. Width is scaled with it so W/L -- and "
                    "therefore gm at the same current -- is unchanged."
                ),
                expect={
                    "dc_gain_db": f"up by roughly {20 * math.log10(factor):.1f} dB",
                    "ugbw_hz": "down: the devices are larger, so Cgs and Cgd rise",
                    "area": f"up by about {factor ** 2:g}x on these devices",
                },
                costs=(
                    "bandwidth and area. In a deep-submicron node the gain "
                    "improvement is sublinear in L, so expect less than the "
                    "arithmetic says."
                ),
            ))
    if pair:
        out.append(Proposal(
            goal="gain", kind="cascode_the_load",
            devices=[d.name for d in mirror] or [d.name for d in pair],
            changes=[],
            rationale=(
                "Cascoding the load raises output impedance by roughly the "
                "cascode device's own gm x ro, which is a far larger gain "
                "increase than lengthening can give. It is a schematic change "
                "rather than a resize, so it is described here, not staged."
            ),
            expect={"dc_gain_db": "up substantially, often 20-30 dB"},
            costs="output swing, and a bias voltage you now have to generate",
            confidence="structural suggestion; needs a schematic edit by hand",
        ))
    return out


def _bandwidth(circuit, pair, mirror, factor) -> list[Proposal]:
    out: list[Proposal] = []
    tail = _tail_device(circuit)
    if tail and tail.strength:
        changes = []
        if tail.width:
            changes.append((tail.name, "w", _format_si(tail.width * factor)))
        out.append(Proposal(
            goal="bandwidth", kind="more_tail_current",
            devices=[tail.name], changes=changes,
            rationale=(
                f"UGBW is gm/Cload. Raising the tail device's W/L by {factor:g}x "
                f"raises the bias current by about {factor:g}x, and gm with it "
                "-- as the square root of current in strong inversion, closer to "
                "proportionally in weak."
            ),
            expect={
                "ugbw_hz": f"up by {math.sqrt(factor):.2f}x to {factor:g}x "
                           "depending on inversion level",
                "power": f"up by about {factor:g}x in this branch",
            },
            costs="power, and the input pair's overdrive rises, costing headroom",
        ))
    if pair:
        changes = []
        for device in pair:
            if device.length:
                changes.append((device.name, "l",
                                _format_si(device.length / factor)))
        if changes:
            out.append(Proposal(
                goal="bandwidth", kind="shorten_the_pair",
                devices=[d.name for d in pair], changes=changes,
                rationale=(
                    "Shorter channels mean less gate capacitance and a higher "
                    "ft. This is the direct trade against gain, and it is "
                    "usually the wrong one for an input pair."
                ),
                expect={"ugbw_hz": "up", "dc_gain_db": "down",
                        "noise": "flicker noise up: less gate area"},
                costs="gain, matching and flicker noise all get worse. Prefer "
                      "the tail-current route unless power is fixed.",
            ))
    return out


def _noise(circuit, pair, factor) -> list[Proposal]:
    if not pair:
        return []
    changes: list[tuple[str, str, str]] = []
    for device in pair:
        if device.width:
            changes.append((device.name, "w", _format_si(device.width * factor)))
        if device.length:
            changes.append((device.name, "l", _format_si(device.length * factor)))
    improvement = factor      # 1/f power goes as 1/(WL), so amplitude as 1/sqrt(WL)
    return [Proposal(
        goal="noise", kind="more_input_pair_area",
        devices=[d.name for d in pair], changes=changes,
        rationale=(
            "Flicker noise power is inversely proportional to gate area. "
            f"Scaling both W and L by {factor:g}x multiplies the area by "
            f"{factor ** 2:g}x, which cuts the input-referred 1/f voltage by "
            f"about {improvement:g}x."
        ),
        expect={
            "flicker_noise": f"down by roughly {improvement:g}x in amplitude",
            "offset_sigma": f"down by about {factor:g}x (Pelgrom)",
            "ugbw_hz": "down: input capacitance rises with area",
        },
        costs="input capacitance and area. If the source impedance is high, "
              "the added Cgs may cost more bandwidth than the noise is worth.",
    )]


def _matching(circuit, pair, mirror, factor) -> list[Proposal]:
    out: list[Proposal] = []
    for diff in circuit.differential_pairs():
        if diff.matched:
            continue
        left = circuit.devices[diff.left]
        changes = [(diff.right, key, left.params[key])
                   for key in ("w", "l", "nf", "m") if key in left.params]
        out.append(Proposal(
            goal="matching", kind="match_the_pair",
            devices=[diff.left, diff.right], changes=changes,
            rationale=(
                f"{diff.left} and {diff.right} are a differential pair with "
                "different geometry. Any difference appears directly as "
                f"input-referred offset. This copies {diff.left}'s geometry "
                f"onto {diff.right}."
            ),
            expect={"offset_sigma": "down to the random mismatch floor",
                    "even_order_distortion": "down"},
            costs="nothing, unless the asymmetry was deliberate -- ask first",
            confidence="high: this is a correctness fix, not a trade",
        ))
    if pair:
        area_gain = math.sqrt(factor ** 2)
        changes = []
        for device in pair:
            if device.width:
                changes.append((device.name, "w", _format_si(device.width * factor)))
            if device.length:
                changes.append((device.name, "l", _format_si(device.length * factor)))
        if changes:
            out.append(Proposal(
                goal="matching", kind="more_area_for_pelgrom",
                devices=[d.name for d in pair], changes=changes,
                rationale=(
                    "Threshold mismatch falls as one over the square root of "
                    f"gate area (Pelgrom). Scaling W and L by {factor:g}x each "
                    f"gives {factor ** 2:g}x the area and about {area_gain:g}x "
                    "less offset sigma."
                ),
                expect={"offset_sigma": f"down by about {area_gain:g}x",
                        "flicker_noise": f"down by about {factor:g}x"},
                costs="area and input capacitance, so bandwidth",
            ))
    return out


def _headroom(circuit, pair, mirror, factor) -> list[Proposal]:
    targets = [d for d in mirror if d.width] or [d for d in pair if d.width]
    if not targets:
        return []
    changes = [(d.name, "w", _format_si(d.width * factor)) for d in targets]
    return [Proposal(
        goal="headroom", kind="widen_at_constant_current",
        devices=[d.name for d in targets], changes=changes,
        rationale=(
            "Overdrive voltage goes as the square root of I/(W/L). Widening at "
            f"the same current by {factor:g}x drops Vdsat by about "
            f"{math.sqrt(factor):.2f}x, which is swing given back to the output."
        ),
        expect={"output_swing": f"up by roughly {math.sqrt(factor):.2f}x the "
                                "overdrive that was removed",
                "gm": "up slightly at the same current"},
        costs="area, capacitance, and devices closer to weak inversion where "
              "they are slower and match differently",
    )]


def _power(circuit, mirror, factor) -> list[Proposal]:
    tail = _tail_device(circuit)
    if not tail or not tail.width:
        return []
    return [Proposal(
        goal="power", kind="less_tail_current",
        devices=[tail.name],
        changes=[(tail.name, "w", _format_si(tail.width / factor))],
        rationale=(
            f"Dividing the tail device's W/L by {factor:g} cuts the branch "
            "current by about the same factor."
        ),
        expect={"power": f"down by about {factor:g}x in this branch",
                "ugbw_hz": f"down by {math.sqrt(factor):.2f}x to {factor:g}x",
                "noise": "thermal noise up: less gm"},
        costs="bandwidth, slew rate and noise all get worse together",
    )]


def _tail_device(circuit: Circuit) -> Device | None:
    """The device sinking or sourcing a differential pair's tail."""
    for pair in circuit.differential_pairs():
        for device in circuit.mos_devices():
            if device.drain == pair.tail and device.name not in (pair.left, pair.right):
                return device
    return None


# -- turning review findings into changes -----------------------------------
def _fix_findings(circuit: Circuit, findings: list[Finding]) -> list[Proposal]:
    out: list[Proposal] = []
    for finding in findings:
        if finding.kind == "diff_pair_mismatch" and len(finding.devices) == 2:
            left, right = finding.devices
            reference = circuit.devices.get(left)
            if not reference:
                continue
            out.append(Proposal(
                goal="fix", kind="match_the_pair",
                devices=finding.devices,
                changes=[(right, key, reference.params[key])
                         for key in ("w", "l", "nf", "m") if key in reference.params],
                rationale=f"{finding.message} Copying {left}'s geometry onto {right}.",
                expect={"offset_sigma": "down to the random mismatch floor"},
                costs="none, if the asymmetry was accidental. Confirm it was.",
                confidence="high: correctness fix",
            ))
        elif finding.kind == "mirror_unit_mismatch" and len(finding.devices) == 2:
            reference_name, output_name = finding.devices
            reference = circuit.devices.get(reference_name)
            output = circuit.devices.get(output_name)
            if not reference or not output or not reference.strength or not output.strength:
                continue
            ratio = output.strength / reference.strength
            unit_fingers = reference.fingers or 1
            wanted = max(1, round(ratio * unit_fingers))
            out.append(Proposal(
                goal="fix", kind="rebuild_mirror_from_unit_devices",
                devices=finding.devices,
                changes=[
                    (output_name, "w", reference.params.get("w", "")),
                    (output_name, "l", reference.params.get("l", "")),
                    (output_name, "nf", str(int(wanted))),
                ],
                rationale=(
                    f"{finding.message} Rebuilding {output_name} from the same "
                    f"unit device as {reference_name} with nf={int(wanted)} keeps "
                    f"the {ratio:.3g}x ratio while making every finger identical."
                ),
                expect={"mirror_accuracy": "markedly better: edge effects, LOD "
                                           "and WPE now cancel between branches"},
                costs="the ratio is rounded to a whole number of unit devices, "
                      f"so {ratio:.4g}x becomes {wanted / unit_fingers:.4g}x",
                confidence="high, but check the rounded ratio is acceptable",
            ))
        elif finding.kind == "min_length_analog" and finding.devices:
            device = circuit.devices.get(finding.devices[0])
            if not device or not device.length:
                continue
            out.append(Proposal(
                goal="fix", kind="lengthen_at_constant_gm",
                devices=[device.name],
                changes=_scale_length(device, 4.0, hold_gm=True),
                rationale=(
                    f"{finding.message} Four times the length, with width "
                    "scaled to match so gm is unchanged."
                ),
                expect={"dc_gain_db": "up roughly 12 dB", "ugbw_hz": "down",
                        "flicker_noise": "down"},
                costs="bandwidth and area",
            ))
    return out


def summarise(proposals: list[Proposal], goal: str) -> dict:
    return {
        "goal": goal,
        "goal_means": GOALS.get(goal, ""),
        "count": len(proposals),
        "proposals": [p.as_dict() for p in proposals],
        "how_to_apply": (
            "Each proposal's changes go straight into a transaction: tx_begin, "
            "then tx_stage for each, tx_diff to show the designer, tx_commit."
        ),
        "caveat": (
            "These are textbook first-order scalings. In a deep-submicron "
            "node they are sublinear and short-channel effects matter. "
            "Simulate before reporting any of this as an improvement."
        ),
    }


# -- exploring, rather than guessing ---------------------------------------
@dataclass
class Candidate:
    label: str
    changes: list[tuple[str, str, str]]
    metrics: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "changes": [{"instance": i, "parameter": p, "value": v}
                        for i, p, v in self.changes],
            "metrics": self.metrics,
        }


def sweep_plan(
    circuit: Circuit,
    instances: list[str],
    parameter: str,
    multipliers: list[float],
) -> list[Candidate]:
    """One candidate per multiplier, scaling a parameter on some devices.

    A design loop that changes one thing, simulates, and changes it again is
    doing a slow bisection by hand. Generating the candidates up front means
    the simulations can be started together and the results compared as a
    set -- which is also the only honest way to see a trade-off.
    """
    missing = [name for name in instances if name not in circuit.devices]
    if missing:
        raise ValueError(f"not instances in this cell: {', '.join(missing)}")
    plan: list[Candidate] = []
    for multiplier in multipliers:
        changes: list[tuple[str, str, str]] = []
        for name in instances:
            device = circuit.devices[name]
            current = device.value(parameter)
            if current is None:
                raise ValueError(
                    f"{name} has no numeric {parameter!r} to scale; it is "
                    f"{device.params.get(parameter)!r}"
                )
            changes.append((name, parameter, _format_si(current * multiplier)))
        plan.append(Candidate(label=f"{parameter}x{multiplier:g}", changes=changes))
    return plan


def pareto(candidates: list[Candidate], objectives: dict[str, str]) -> dict:
    """The non-dominated candidates, given which way is better per metric.

    A candidate is dominated when another is at least as good on every
    objective and strictly better on one. What survives is the set where no
    choice is free -- which is exactly the set worth showing a designer.
    """
    for metric, direction in objectives.items():
        if direction not in ("max", "min"):
            raise ValueError(
                f"objective {metric!r} must be 'max' or 'min', not {direction!r}"
            )
    usable = [c for c in candidates
              if all(m in c.metrics for m in objectives)]
    skipped = [c.label for c in candidates if c not in usable]

    def better_or_equal(a: Candidate, b: Candidate, metric: str) -> bool:
        if objectives[metric] == "max":
            return a.metrics[metric] >= b.metrics[metric]
        return a.metrics[metric] <= b.metrics[metric]

    def strictly_better(a: Candidate, b: Candidate, metric: str) -> bool:
        if objectives[metric] == "max":
            return a.metrics[metric] > b.metrics[metric]
        return a.metrics[metric] < b.metrics[metric]

    front: list[Candidate] = []
    for candidate in usable:
        dominated = any(
            other is not candidate
            and all(better_or_equal(other, candidate, m) for m in objectives)
            and any(strictly_better(other, candidate, m) for m in objectives)
            for other in usable
        )
        if not dominated:
            front.append(candidate)

    return {
        "objectives": objectives,
        "evaluated": len(usable),
        "skipped_missing_metrics": skipped,
        "front": [c.as_dict() for c in front],
        "dominated": [c.label for c in usable if c not in front],
        "headline": (
            f"{len(front)} of {len(usable)} candidates are on the Pareto front"
            if usable else "no candidate had all the objective metrics"
        ),
        "note": (
            "Every candidate on the front is a real choice: none is better than "
            "another on all counts. Show the designer the trade, do not pick."
        ),
    }
