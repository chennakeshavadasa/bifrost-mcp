"""Operating point: are the devices where the sizing said they would be?

This is the first verification tier in the design-down/verify-up flow, and
the one most often skipped. A schematic can pass every structural check, give
a believable AC response, and still have the input pair in triode -- at which
point every number above it is fiction.

The check is deliberately cheap and early: regions first, then gm/ID against
what the sizing method intended. Nothing here needs a waveform; it needs the
DC operating point, which is one short analysis.

Rather than parse Spectre's op-point PSF -- whose struct layout varies by
version and simulator -- this reads a plain table that the OCEAN helper in
examples/ocean/oppoint.ocn writes. The format is ours, so it does not drift:

    OP M1 region=2 id=2.5e-05 gm=3.1e-04 gds=4.2e-06 vgs=0.62 vds=0.45 vth=0.41
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .review import SEVERITIES, Finding
from .topology import Circuit

OP_LINE = re.compile(r"^OP\s+(?P<name>\S+)\s+(?P<body>.*)$")
KV = re.compile(r"(\w+)=([-+0-9.eE]+|\w+)")

#: BSIM region codes, as Spectre reports them.
REGIONS = {0: "cutoff", 1: "triode", 2: "saturation", 3: "subthreshold",
           4: "breakdown"}

#: What gm/ID a device in each role is usually aiming for, in 1/V. These are
#: the ranges the H4 sizing rules imply, not laws: a chopped input pair or a
#: class-AB output stage will sit outside them for good reasons.
ROLE_GM_ID = {
    "differential pair": (10.0, 25.0),
    "current mirror reference": (5.0, 20.0),
    "current mirror output": (5.0, 20.0),
    "tail": (5.0, 20.0),
}

#: How much Vds margin over Vdsat counts as comfortable saturation.
VDS_MARGIN_V = 0.05


@dataclass
class DevicePoint:
    name: str
    values: dict[str, float] = field(default_factory=dict)
    region_text: str = ""

    def get(self, key: str) -> float | None:
        return self.values.get(key)

    @property
    def gm_id(self) -> float | None:
        gm, current = self.get("gm"), self.get("id")
        if gm is None or not current:
            return None
        return gm / abs(current)

    @property
    def vdsat(self) -> float | None:
        explicit = self.get("vdsat")
        if explicit is not None:
            return abs(explicit)
        # Fall back on the square-law estimate when the simulator did not
        # report one: 2 / (gm/Id) is the overdrive in strong inversion.
        ratio = self.gm_id
        return (2.0 / ratio) if ratio else None

    @property
    def gain(self) -> float | None:
        gm, gds = self.get("gm"), self.get("gds")
        if gm is None or not gds:
            return None
        return gm / abs(gds)

    def as_dict(self) -> dict:
        payload = {"device": self.name, "region": self.region_text}
        for key in ("id", "gm", "gds", "vgs", "vds", "vth", "vdsat"):
            if key in self.values:
                payload[key] = self.values[key]
        if self.gm_id is not None:
            payload["gm_id"] = round(self.gm_id, 3)
        if self.gain is not None:
            payload["gm_over_gds"] = round(self.gain, 1)
        return payload


def parse_op_table(text: str) -> dict[str, DevicePoint]:
    """Read the OP lines written by the OCEAN helper."""
    points: dict[str, DevicePoint] = {}
    for raw in text.splitlines():
        match = OP_LINE.match(raw.strip())
        if not match:
            continue
        point = DevicePoint(name=match.group("name"))
        for key, value in KV.findall(match.group("body")):
            try:
                point.values[key.lower()] = float(value)
            except ValueError:
                if key.lower() == "region":
                    point.region_text = value
        region = point.values.get("region")
        if region is not None and not point.region_text:
            point.region_text = REGIONS.get(int(region), f"region {int(region)}")
        points[point.name] = point
    return points


def device_roles(circuit: Circuit) -> dict[str, str]:
    """Which structural role each device plays, for the gm/ID expectations."""
    roles: dict[str, str] = {}
    for pair in circuit.differential_pairs():
        roles[pair.left] = "differential pair"
        roles[pair.right] = "differential pair"
        for device in circuit.mos_devices():
            if device.drain == pair.tail and device.name not in (pair.left, pair.right):
                roles.setdefault(device.name, "tail")
    for mirror in circuit.current_mirrors():
        roles.setdefault(mirror.reference, "current mirror reference")
        for name in mirror.outputs:
            roles.setdefault(name, "current mirror output")
    return roles


def check(
    points: dict[str, DevicePoint],
    circuit: Circuit | None = None,
    plan: dict[str, dict] | None = None,
) -> list[Finding]:
    """Regions, then gm/ID against the plan. Most severe first."""
    findings: list[Finding] = []
    roles = device_roles(circuit) if circuit else {}
    plan = plan or {}

    if not points:
        return [Finding(
            "high", "no_operating_point",
            "the file contained no OP lines",
            detail="Nothing could be checked. Run the analysis with the "
                   "oppoint.ocn helper, which writes the table this reads.",
        )]

    for name, point in sorted(points.items()):
        role = roles.get(name, "")
        findings += _check_region(name, point, role)
        findings += _check_gm_id(name, point, role, plan.get(name, {}))
        findings += _check_headroom(name, point)

    order = {s: i for i, s in enumerate(SEVERITIES)}
    findings.sort(key=lambda f: (order.get(f.severity, 9), f.kind, f.devices))
    return findings


def _check_region(name: str, point: DevicePoint, role: str) -> list[Finding]:
    region = point.region_text or ""
    if not region:
        return []
    where = f" ({role})" if role else ""
    if region == "saturation":
        return []
    if region == "triode":
        return [Finding(
            "high", "device_in_triode",
            f"{name}{where} is in triode, not saturation",
            devices=[name],
            detail="A transistor in triode has almost no output resistance, so "
                   "any gain calculated from this operating point is fiction. "
                   "This usually means too little headroom or too much current.",
            suggestion="Widen it to lower its overdrive, lower the bias current, "
                       "or find the headroom somewhere else in the stack.",
        )]
    if region == "cutoff":
        return [Finding(
            "high", "device_in_cutoff",
            f"{name}{where} is off",
            devices=[name],
            detail="The device is carrying no current. Either the bias is wrong "
                   "or the circuit is not doing what the schematic suggests.",
        )]
    if region == "subthreshold":
        severity = "medium" if role in ("differential pair", "tail") else "low"
        return [Finding(
            severity, "device_subthreshold",
            f"{name}{where} is in subthreshold",
            devices=[name],
            detail="Weak inversion gives the best gm per amp and the worst "
                   "speed and matching. Deliberate in a low-power design, a "
                   "surprise in a fast one.",
            suggestion="Confirm this is what the sizing intended.",
        )]
    return [Finding(
        "medium", "device_region",
        f"{name}{where} is in {region}", devices=[name],
    )]


def _check_gm_id(name: str, point: DevicePoint, role: str,
                 planned: dict) -> list[Finding]:
    ratio = point.gm_id
    if ratio is None:
        return []
    where = f" ({role})" if role else ""

    wanted = planned.get("gm_id")
    if wanted:
        tolerance = planned.get("tolerance", 0.25)
        if abs(ratio - wanted) > wanted * tolerance:
            return [Finding(
                "high", "gm_id_off_plan",
                f"{name}{where} has gm/ID of {ratio:.1f}/V but the plan said "
                f"{wanted:.1f}/V",
                devices=[name],
                detail="The sizing method chose this operating point for a "
                       "reason -- noise, bandwidth or swing. Landing somewhere "
                       "else means the device is not doing the job it was sized "
                       "for, whatever the AC response looks like.",
                suggestion="Re-derive the width from the actual current, or "
                           "correct the current.",
            )]
        return []

    span = ROLE_GM_ID.get(role)
    if not span:
        return []
    low, high = span
    if low <= ratio <= high:
        return []
    direction = "below" if ratio < low else "above"
    detail = (
        "Low gm/ID means strong inversion: fast, poor noise per amp, large "
        "overdrive." if ratio < low else
        "High gm/ID means weak inversion: efficient and quiet, but slow and "
        "matching is worse."
    )
    return [Finding(
        "medium", "gm_id_unusual",
        f"{name}{where} has gm/ID of {ratio:.1f}/V, {direction} the "
        f"{low:.0f}-{high:.0f}/V usually chosen for this role",
        devices=[name], detail=detail,
        suggestion="Fine if deliberate. Say which constraint drove it.",
    )]


def _check_headroom(name: str, point: DevicePoint) -> list[Finding]:
    vds, vdsat = point.get("vds"), point.vdsat
    if vds is None or vdsat is None:
        return []
    margin = abs(vds) - abs(vdsat)
    if margin >= VDS_MARGIN_V:
        return []
    if margin < 0:
        return []        # already reported as triode by the region check
    return [Finding(
        "medium", "tight_headroom",
        f"{name} is only {margin * 1000:.0f} mV above its saturation voltage",
        devices=[name],
        detail="It is in saturation now, but there is almost nothing left for "
               "process corners, temperature or signal swing. This is the kind "
               "of margin that disappears at the slow corner.",
        suggestion="Widen the device to lower Vdsat, or find headroom elsewhere.",
    )]


def summarise(points: dict[str, DevicePoint], findings: list[Finding]) -> dict:
    counts = {s: 0 for s in SEVERITIES}
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    regions: dict[str, int] = {}
    for point in points.values():
        regions[point.region_text or "unknown"] = (
            regions.get(point.region_text or "unknown", 0) + 1
        )
    in_saturation = regions.get("saturation", 0)
    headline = (
        f"{in_saturation}/{len(points)} devices in saturation"
        if points else "no devices"
    )
    if counts["high"]:
        headline += f"; {counts['high']} issue(s) worth stopping for"
    return {
        "devices": len(points),
        "regions": regions,
        "counts": counts,
        "headline": headline,
        "operating_points": [p.as_dict() for p in points.values()],
        "findings": [f.as_dict() for f in findings],
    }


# -- H4: the sizing rules, checked rather than remembered -------------------
#: A load whose gm is close to the input pair's eats gain and adds noise.
#: The flow's H4 rule is "load gm 2-3x below input gm"; anything under this
#: ratio is worth raising.
LOAD_GM_RATIO_MIN = 2.0

#: Mirrors want long channels: their job is to be a current source, and
#: output resistance goes with length. The rule is relative to the input
#: pair, which is sized for gm rather than for ro.
MIRROR_LENGTH_RATIO_MIN = 1.5


def check_h4(circuit: Circuit,
             points: dict[str, DevicePoint] | None = None) -> list[Finding]:
    """The H4 sizing rules, as checks instead of things to remember.

    Two of the three are checkable: the load-to-input gm ratio needs an
    operating point, and the mirror length rule needs only the netlist. The
    third -- choosing gm/ID from noise, bandwidth and swing -- is a method
    rather than a rule, and shows up as the per-role gm/ID ranges above.
    """
    findings: list[Finding] = []
    pairs = circuit.differential_pairs()
    mirrors = circuit.current_mirrors()

    # -- load gm against input gm -----------------------------------------
    if points and pairs:
        pair_names = {pairs[0].left, pairs[0].right}
        input_gm = [
            points[n].get("gm") for n in pair_names
            if n in points and points[n].get("gm")
        ]
        load_names = {
            name for mirror in mirrors
            for name in [mirror.reference, *mirror.outputs]
        } - pair_names
        if input_gm:
            reference_gm = sum(input_gm) / len(input_gm)
            for name in sorted(load_names):
                point = points.get(name)
                gm = point.get("gm") if point else None
                if not gm or not reference_gm:
                    continue
                ratio = reference_gm / gm
                if ratio >= LOAD_GM_RATIO_MIN:
                    continue
                findings.append(Finding(
                    "medium", "h4_load_gm_too_high",
                    f"load {name} has gm only {ratio:.1f}x below the input "
                    f"pair's, where the sizing rule asks for "
                    f"{LOAD_GM_RATIO_MIN:.0f}-3x",
                    devices=[name],
                    detail="A load with comparable gm both divides the gain "
                           "and contributes its own thermal noise in direct "
                           "proportion. Keeping it well below the input gm is "
                           "what makes the input pair set the noise.",
                    suggestion=f"Lengthen {name}, or narrow it, until its gm is "
                               "two to three times below the input pair's.",
                ))

    # -- long channels in mirrors -----------------------------------------
    if pairs and mirrors:
        pair_lengths = [
            circuit.devices[n].length for n in (pairs[0].left, pairs[0].right)
            if n in circuit.devices and circuit.devices[n].length
        ]
        if pair_lengths:
            reference_length = sum(pair_lengths) / len(pair_lengths)
            for mirror in mirrors:
                for name in [mirror.reference, *mirror.outputs]:
                    device = circuit.devices.get(name)
                    if not device or not device.length:
                        continue
                    if device.length >= reference_length * MIRROR_LENGTH_RATIO_MIN:
                        continue
                    findings.append(Finding(
                        "medium", "h4_short_mirror",
                        f"current mirror device {name} is l="
                        f"{device.params.get('l')}, no longer than the input "
                        "pair",
                        devices=[name],
                        detail="A mirror's job is to be a current source, and "
                               "its output resistance goes with length. The "
                               "input pair is sized for gm and can be short; a "
                               "mirror sized the same way is a poor current "
                               "source and a direct noise contributor.",
                        suggestion="Lengthen the mirror devices, keeping W/L "
                                   "the same so the current is unchanged.",
                    ))
    return findings
