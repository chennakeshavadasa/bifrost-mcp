"""An automated first-pass review of an analog schematic.

This is the part that is worth more than the transport. An agent with a
netlist can tell you what is there; an agent with this can tell you what is
*wrong with* what is there, in the vocabulary a designer actually uses:
matching, ratios, headroom, flicker noise.

Every finding names the devices, says why it matters, and says what to check.
None of them is a verdict -- a deliberate asymmetry is a perfectly normal
thing to find in a real circuit -- so they are written as questions a
reviewer would ask, not as errors.

All of it is computed locally from a netlist that was read exactly. It costs
no round trips, which is the whole point over a link this slow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from .topology import Circuit

SEVERITIES = ("high", "medium", "low", "info")


@dataclass
class Finding:
    severity: str
    kind: str
    message: str
    devices: list[str] = field(default_factory=list)
    detail: str = ""
    suggestion: str = ""

    def as_dict(self) -> dict:
        payload = {"severity": self.severity, "kind": self.kind,
                   "message": self.message}
        if self.devices:
            payload["devices"] = self.devices
        if self.detail:
            payload["detail"] = self.detail
        if self.suggestion:
            payload["suggestion"] = self.suggestion
        return payload


@dataclass
class ReviewOptions:
    #: Process minimum length. Devices at or very near it in an analog role
    #: are flagged. None means "infer the smallest length used in the design".
    min_length: float | None = None
    #: A mirror ratio is "clean" if it is a ratio of integers no larger than
    #: this. 1:3 matches well from unit devices; 1:3.7 does not.
    max_unit_ratio: int = 16
    #: Relative tolerance when deciding whether a ratio is that clean ratio.
    ratio_tolerance: float = 0.02
    #: Flag analog devices whose length is within this factor of the minimum.
    min_length_factor: float = 1.5


def review(circuit: Circuit, options: ReviewOptions | None = None) -> list[Finding]:
    """Run every check and return findings, most severe first."""
    opts = options or ReviewOptions()
    findings: list[Finding] = []
    pairs = circuit.differential_pairs()
    mirrors = circuit.current_mirrors()

    findings += _check_parse(circuit)
    findings += _check_open_terminals(circuit)
    findings += _check_floating_gates(circuit)
    findings += _check_pairs(circuit, pairs)
    findings += _check_mirrors(circuit, mirrors, opts)
    findings += _check_lengths(circuit, pairs, mirrors, opts)
    findings += _check_bulk(circuit)
    findings += _check_pair_loading(circuit, pairs)
    findings += _check_missing_geometry(circuit)

    order = {s: i for i, s in enumerate(SEVERITIES)}
    findings.sort(key=lambda f: (order.get(f.severity, 9), f.kind))
    return findings


# -- individual checks ------------------------------------------------------
def _check_parse(circuit: Circuit) -> list[Finding]:
    return [
        Finding("high", "netlist", warning,
                detail="The netlist could not be read unambiguously, so every "
                       "other finding below may be built on bad data.")
        for warning in circuit.parse_warnings
    ]


def _check_open_terminals(circuit: Circuit) -> list[Finding]:
    out: list[Finding] = []
    for device in circuit.devices.values():
        if device.open_terminals:
            out.append(Finding(
                "high", "open_terminal",
                f"{device.name} has unconnected terminal(s): "
                f"{', '.join(device.open_terminals)}",
                devices=[device.name],
                detail="An open terminal in a schematic is almost always a "
                       "wiring mistake; it will usually fail LVS and may "
                       "simulate as something plausible but wrong.",
                suggestion="Open the schematic and check the connection.",
            ))
    return out


def _check_floating_gates(circuit: Circuit) -> list[Finding]:
    out: list[Finding] = []
    for name, net in circuit.nets.items():
        if net.is_supply or net.role == "pin" or net.degree != 1:
            continue
        device_name, terminal = net.pins[0]
        if terminal in ("G", "g", "GATE"):
            out.append(Finding(
                "high", "floating_gate",
                f"the gate of {device_name} is on net {name!r}, which nothing "
                "else connects to",
                devices=[device_name],
                detail="A floating gate has no defined potential. In "
                       "simulation it often settles somewhere convenient and "
                       "hides the problem until silicon.",
                suggestion="Check whether a bias or signal connection is missing.",
            ))
    return out


def _check_pairs(circuit: Circuit, pairs) -> list[Finding]:
    out: list[Finding] = []
    for pair in pairs:
        if pair.matched:
            continue
        left = circuit.devices[pair.left]
        right = circuit.devices[pair.right]
        same_total = (
            left.total_width is not None
            and right.total_width is not None
            and abs(left.total_width - right.total_width)
            <= 1e-9 * max(left.total_width, 1e-18)
        )
        finger_only = same_total and all(
            d.startswith(("nf:", "w:")) for d in pair.mismatch
        )
        detail = (
            "The two halves of a differential pair must be identical devices. "
            "Any difference becomes input-referred offset directly, and no "
            "amount of layout care recovers it."
        )
        if finger_only:
            detail += (
                " Here the total widths are equal, so a plain parameter dump "
                "looks correct -- the devices differ only in how that width is "
                "split into fingers, which changes both matching and parasitics."
            )
        out.append(Finding(
            "high", "diff_pair_mismatch",
            f"differential pair {pair.left}/{pair.right} is not matched: "
            + "; ".join(pair.mismatch),
            devices=[pair.left, pair.right],
            detail=detail,
            suggestion=f"Make {pair.right} identical to {pair.left} unless the "
                       "asymmetry is deliberate and documented.",
        ))
    return out


def _check_mirrors(circuit: Circuit, mirrors, opts: ReviewOptions) -> list[Finding]:
    out: list[Finding] = []
    for mirror in mirrors:
        reference = circuit.devices[mirror.reference]
        for output_name, ratio in mirror.ratios.items():
            output = circuit.devices[output_name]
            if ratio is None:
                out.append(Finding(
                    "info", "mirror_ratio_unknown",
                    f"could not compute the ratio of {output_name} to "
                    f"{mirror.reference}: geometry is missing",
                    devices=[mirror.reference, output_name],
                ))
                continue

            # Fingers must match for unit-device matching, whatever the ratio.
            if reference.width and output.width and \
                    abs(reference.width - output.width) > 1e-18:
                out.append(Finding(
                    "high", "mirror_unit_mismatch",
                    f"mirror {mirror.reference} -> {output_name} achieves its "
                    f"{ratio:.3g}x ratio with a different finger width",
                    devices=[mirror.reference, output_name],
                    detail=(
                        f"{mirror.reference} has w={reference.params.get('w')} "
                        f"and {output_name} has w={output.params.get('w')}. A "
                        "mirror matches well when every branch is built from "
                        "identical unit devices and the ratio comes from the "
                        "number of them (nf or m). Ratios made by changing the "
                        "finger width match far worse, because edge effects and "
                        "LOD/WPE no longer cancel."
                    ),
                    suggestion="Give both the same w and set the ratio with nf "
                               "or m instead.",
                ))

            if abs(ratio - 1.0) < opts.ratio_tolerance:
                continue
            clean = _clean_ratio(ratio, opts)
            if clean is None:
                out.append(Finding(
                    "medium", "mirror_ratio_awkward",
                    f"mirror {mirror.reference} -> {output_name} has ratio "
                    f"{ratio:.4g}, which is not a simple ratio of unit devices",
                    devices=[mirror.reference, output_name],
                    detail="A mirror ratio that is not a ratio of small "
                           "integers cannot be laid out as identical unit "
                           "devices, so its accuracy depends on how well two "
                           "different geometries track -- which is poorly.",
                    suggestion="Round the ratio to something like 1:2, 1:3 or "
                               "2:5 and absorb the difference elsewhere.",
                ))
    return out


def _clean_ratio(ratio: float, opts: ReviewOptions) -> Fraction | None:
    if ratio <= 0:
        return None
    candidate = Fraction(ratio).limit_denominator(opts.max_unit_ratio)
    if candidate.numerator > opts.max_unit_ratio:
        return None
    if candidate == 0:
        return None
    if abs(float(candidate) - ratio) / ratio <= opts.ratio_tolerance:
        return candidate
    return None


def _analog_role_devices(circuit: Circuit, pairs, mirrors) -> dict[str, str]:
    roles: dict[str, str] = {}
    for pair in pairs:
        roles[pair.left] = "differential pair"
        roles[pair.right] = "differential pair"
    for mirror in mirrors:
        roles[mirror.reference] = "current mirror reference"
        for name in mirror.outputs:
            roles.setdefault(name, "current mirror output")
    return roles


def _check_lengths(circuit: Circuit, pairs, mirrors,
                   opts: ReviewOptions) -> list[Finding]:
    roles = _analog_role_devices(circuit, pairs, mirrors)
    if not roles:
        return []
    lengths = [d.length for d in circuit.mos_devices() if d.length]
    if not lengths:
        return []
    minimum = opts.min_length if opts.min_length else min(lengths)
    out: list[Finding] = []
    for name, role in sorted(roles.items()):
        device = circuit.devices.get(name)
        if not device or not device.length:
            continue
        if device.length <= minimum * opts.min_length_factor:
            out.append(Finding(
                "medium", "min_length_analog",
                f"{name} is a {role} at l={device.params.get('l')}, at or near "
                "the shortest length in this design",
                devices=[name],
                detail=(
                    "Short channels give poor output conductance, so low "
                    "intrinsic gain; they also match worse and have more "
                    "flicker noise. For a pair or a mirror that is usually the "
                    "wrong trade, unless the circuit is speed-limited or the "
                    "path is chopped."
                ),
                suggestion="Consider several times the minimum length, scaling "
                           "width to hold gm/Id, and check what it costs in "
                           "bandwidth.",
            ))
    return out


def _check_bulk(circuit: Circuit) -> list[Finding]:
    out: list[Finding] = []
    for device in circuit.mos_devices():
        bulk, source = device.bulk, device.source
        if not bulk or not source:
            continue
        if bulk == source:
            continue
        role = circuit.net_role(bulk)
        wanted = "supply_high" if device.kind == "pmos" else "supply_low"
        if role == wanted:
            continue                      # bulk to the rail: normal
        out.append(Finding(
            "medium", "bulk_tie",
            f"{device.name} has its bulk on {bulk!r}, which is neither its "
            f"source ({source!r}) nor the expected rail",
            devices=[device.name],
            detail="Body effect raises the threshold and costs headroom, and "
                   "an unexpected bulk net can be a wiring mistake. It is also "
                   "a perfectly normal thing to do deliberately in a triple-well "
                   "or stacked design.",
            suggestion="Confirm this is intentional.",
        ))
    return out


def _check_pair_loading(circuit: Circuit, pairs) -> list[Finding]:
    out: list[Finding] = []
    for pair in pairs:
        left = circuit.devices[pair.left].drain
        right = circuit.devices[pair.right].drain
        if not left or not right:
            continue
        left_net, right_net = circuit.nets.get(left), circuit.nets.get(right)
        if not left_net or not right_net:
            continue
        if left_net.degree == right_net.degree:
            continue
        out.append(Finding(
            "medium", "asymmetric_loading",
            f"the drains of {pair.left}/{pair.right} see different numbers of "
            f"connections ({left}: {left_net.degree}, {right}: "
            f"{right_net.degree})",
            devices=[pair.left, pair.right],
            detail="Asymmetric loading on a differential pair unbalances the "
                   "two halves, which shows up as offset and as even-order "
                   "distortion. It is expected in a single-ended-output stage, "
                   "where one side is deliberately the output.",
            suggestion="If this is a fully differential stage, balance the "
                       "loading. If it is single-ended, ignore this.",
        ))
    return out


def _check_missing_geometry(circuit: Circuit) -> list[Finding]:
    missing = [
        d.name for d in circuit.mos_devices()
        if d.width is None or d.length is None
    ]
    if not missing:
        return []
    return [Finding(
        "info", "geometry_unknown",
        f"{len(missing)} device(s) have no readable w/l: {', '.join(missing[:8])}"
        + (" ..." if len(missing) > 8 else ""),
        devices=missing[:8],
        detail="These were left out of the sizing checks. Either the parameter "
               "whitelist in agent.il does not cover this device, or the values "
               "are expressions rather than numbers.",
        suggestion="Use get_instance on one of them to see every CDF parameter.",
    )]


def summarise(findings: list[Finding]) -> dict:
    counts = {s: 0 for s in SEVERITIES}
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    headline = "nothing flagged"
    if counts["high"]:
        headline = (f"{counts['high']} issue(s) worth stopping for")
    elif counts["medium"]:
        headline = f"{counts['medium']} thing(s) worth a second look"
    return {"counts": counts, "headline": headline,
            "findings": [f.as_dict() for f in findings]}
