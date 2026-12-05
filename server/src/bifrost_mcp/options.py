"""Topology options (H3): two or three ranked candidates, each with its reasons.

The topology is the designer's decision, and this module does not take it.
What it does is the part of the decision that is arithmetic: given a block
spec and a supply, which amplifier structures can physically meet it, and what
each one costs. A telescopic cascode cannot swing 600 mV on a 0.9 V supply no
matter how it is sized; an inverter-based OTA cannot run where two thresholds
and two overdrives do not fit under the rail. Saying so up front, with the
numbers, is cheaper than discovering it after sizing.

The estimates are first order and say so: stage gain from an assumed
intrinsic gain gm/gds, swing and input range from stacked overdrives and
thresholds. The defaults are generic textbook values, not process data, and
every one can be overridden with the designer's own numbers. Nothing here
talks to Virtuoso.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

#: Generic first-order assumptions. Override them with the designer's numbers;
#: they are deliberately not taken from any PDK.
DEFAULT_ASSUMPTIONS = {
    "intrinsic_gain": 20.0,   # gm/gds of one device at a few times minimum L
    "vov": 0.12,              # overdrive (or Vdsat) of each stacked device, V
    "vth": 0.40,              # threshold magnitude, V
}

#: Spec metrics this module reads. Anything else is reported as ignored rather
#: than silently dropped.
KNOWN_METRICS = {
    "dc_gain_db": "low-frequency voltage gain, dB",
    "ugbw_hz": "unity-gain bandwidth",
    "phase_margin_deg": "phase margin",
    "output_swing_v": "single-ended peak-to-peak output swing, V",
    "input_cm_v": "required input common-mode range, {min, max} in V",
    "input_noise_v_rthz": "input-referred noise density",
    "offset_v": "input-referred offset (3 sigma)",
    "power_w": "power",
}

#: Below this 3-sigma offset, sizing alone gets expensive in area and a
#: dynamic technique is usually worth its cost. A generic figure; override it.
OFFSET_BY_AREA_V = 2e-3


@dataclass(frozen=True)
class Topology:
    key: str
    name: str
    #: Devices between the output node and the two rails that must stay in
    #: saturation; output swing is roughly vdd - out_stack * vov.
    out_stack: int
    #: Relative merits, 1 (poor) to 5 (best), used only to break ties between
    #: structures that all meet the hard limits.
    noise: int
    power: int
    speed: int
    strengths: tuple[str, ...]
    costs: tuple[str, ...]
    risks: tuple[str, ...]
    verify_first: tuple[str, ...]

    def gain(self, a: float) -> float:
        """First-order voltage gain for intrinsic gain a."""
        return {
            "five_transistor": a / 2,
            "telescopic": a * a / 2,
            "folded_cascode": a * a / 3,
            "two_stage": (a / 2) * (a / 2),
            "two_stage_cascode": (a * a / 2) * (a / 2),
            "inverter": a,
        }[self.key]

    def input_ranges(self, vdd: float, vth: float,
                     vov: float) -> list[tuple[str, float, float]]:
        """First-order input common-mode range for each input-pair polarity."""
        if self.key == "inverter":                # pinned at the trip point
            return [("both", vdd / 2 - vov / 2, vdd / 2 + vov / 2)]
        if self.key == "telescopic":              # set by the cascode bias
            low = vth + 2 * vov
            return [("nmos", low, low + vov),
                    ("pmos", vdd - low - vov, vdd - low)]
        if self.key == "folded_cascode":          # the pair can reach its rail
            return [("pmos", 0.0, vdd - vth - 2 * vov),
                    ("nmos", vth + 2 * vov, vdd)]
        return [("nmos", vth + 2 * vov, vdd - vov),     # 5T, two-stage
                ("pmos", vov, vdd - vth - 2 * vov)]

    def headroom_needed(self, vth: float, vov: float) -> float:
        """Supply below which the structure cannot bias at all."""
        if self.key == "inverter":
            return 2 * vth + 2 * vov
        if self.key in ("telescopic", "two_stage_cascode"):
            return vth + 5 * vov
        if self.key == "folded_cascode":
            return vth + 4 * vov
        return vth + 3 * vov


LIBRARY: tuple[Topology, ...] = (
    Topology(
        "five_transistor", "five-transistor OTA", 3, noise=3, power=4, speed=4,
        strengths=("simplest structure, fewest poles, easy to stabilise",),
        costs=("gain limited to about half the intrinsic gain",),
        risks=("single-ended output; systematic offset from the mirror",),
        verify_first=("dc_gain_db against the spec; it is usually the limit",),
    ),
    Topology(
        "telescopic", "telescopic cascode", 5, noise=4, power=5, speed=5,
        strengths=("high gain in one stage",
                   ("one current branch, so the best speed per unit current "
                    "of the cascodes")),
        costs=("output swing reduced by five stacked overdrives",
               "narrow input common-mode range, set by the cascode bias"),
        risks=("cascode bias must track the input common mode",
               ("unity-gain feedback is usually impossible: input and output "
                "ranges do not overlap")),
        verify_first=("every cascode device in saturation at the swing extremes",),
    ),
    Topology(
        "folded_cascode", "folded cascode", 4, noise=3, power=3, speed=4,
        strengths=("input common mode can reach one rail",
                   "single dominant pole, stable without compensation"),
        costs=(("two current branches, so roughly twice the current of a "
                "telescopic for the same gm"),
               "the folding current sources add noise"),
        risks=("folding node capacitance sets a non-dominant pole",),
        verify_first=(("current in the folding branch at the input "
                       "common-mode extremes"),),
    ),
    Topology(
        "two_stage", "two-stage Miller OTA", 2, noise=3, power=3, speed=3,
        strengths=("near rail-to-rail output swing", "gain of two stages"),
        costs=("needs Miller compensation, which costs bandwidth",
               "an extra current branch for the second stage"),
        risks=("right-half-plane zero; usually needs a nulling resistor",
               "phase margin depends on the load capacitance"),
        verify_first=("phase_margin_deg at the heaviest load",),
    ),
    Topology(
        "two_stage_cascode", "two-stage OTA with a cascode first stage", 2,
        noise=3, power=2, speed=2,
        strengths=("very high gain", "output swing of a common-source stage"),
        costs=("compensation, and the most current of these options",),
        risks=("more poles to place; compensation is harder",),
        verify_first=("phase_margin_deg, then dc_gain_db across corners",),
    ),
    Topology(
        "inverter", "inverter-based OTA", 2, noise=5, power=5, speed=4,
        strengths=(("current reuse: NMOS and PMOS both contribute gm, so "
                    "the best noise and gm per unit current"),),
        costs=(("needs common-mode stabilisation, usually by auto-zero or "
                "switched-capacitor feedback"),),
        risks=("poor supply rejection",
               "gm and bias move with the supply and the corner",
               "input pinned near the trip point"),
        verify_first=("bias current across supply and corners",),
    ),
)

BY_KEY = {t.key: t for t in LIBRARY}


@dataclass
class Assessment:
    topology: Topology
    estimates: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    concerns: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    score: float = 0.0

    @property
    def viable(self) -> bool:
        return not self.blockers


def _db(x: float) -> float:
    return 20 * math.log10(x) if x > 0 else float("-inf")


def _limits(spec: dict, metric: str) -> tuple[float | None, float | None]:
    entry = spec.get(metric)
    if not isinstance(entry, dict):
        return None, None
    return entry.get("min"), entry.get("max")


#: Gain is bought with channel length or gain boosting, so a shortfall within
#: this many dB is a concern, not a rejection.
GAIN_SLACK_DB = 10.0


def intrinsic_gain_needed(top: Topology, gain_db: float) -> float:
    """The gm/gds per device this structure needs to reach gain_db."""
    target = 10 ** (gain_db / 20)
    lo, hi = 1.0, 1e4
    for _ in range(60):
        mid = math.sqrt(lo * hi)
        if top.gain(mid) < target:
            lo = mid
        else:
            hi = mid
    return hi


def _assess(top: Topology, spec: dict, vdd: float, a: dict) -> Assessment:
    gain_v = top.gain(a["intrinsic_gain"])
    swing = vdd - top.out_stack * a["vov"]
    cm_need = spec.get("input_cm_v")
    want_lo = want_hi = None
    if isinstance(cm_need, dict):
        want_lo, want_hi = cm_need.get("min"), cm_need.get("max")

    def miss(rng: tuple[str, float, float]) -> float:
        _, lo, hi = rng
        return max(0.0, (lo - want_lo) if want_lo is not None else 0.0,
                   (want_hi - hi) if want_hi is not None else 0.0)

    # The polarity that covers the required range best; NMOS when it is a tie.
    pair, low, high = min(top.input_ranges(vdd, a["vth"], a["vov"]), key=miss)
    need = top.headroom_needed(a["vth"], a["vov"])
    # First-order voltages are uncertain by about half an overdrive; a miss
    # inside that band is reported as marginal rather than as impossible.
    slack = a["vov"] / 2
    out = Assessment(top, estimates={
        "dc_gain_db": round(_db(gain_v), 1),
        "output_swing_v": round(max(swing, 0.0), 3),
        "input_cm_v": [round(low, 3), round(high, 3)],
        "input_pair": pair,
        "min_supply_v": round(need, 3),
    })

    if vdd < need:
        out.blockers.append(
            f"needs about {need:.2f} V to bias every device in saturation; "
            f"the supply is {vdd:.2f} V")
    elif vdd < need + a["vov"]:
        out.concerns.append(
            f"only {vdd - need:.2f} V of supply margin above the {need:.2f} V "
            "it needs; the slow corner at low supply may not bias")

    gmin, _ = _limits(spec, "dc_gain_db")
    if gmin is not None:
        est = out.estimates["dc_gain_db"]
        needed = intrinsic_gain_needed(top, gmin)
        out.estimates["intrinsic_gain_needed"] = round(needed, 1)
        if est >= gmin:
            out.reasons.append(f"estimated {est:.0f} dB meets dc_gain_db >= {gmin:g}")
            out.score += min(est - gmin, 20) / 10
        elif est >= gmin - GAIN_SLACK_DB:
            out.concerns.append(
                f"estimated {est:.0f} dB is short of dc_gain_db >= {gmin:g}; it "
                f"needs gm/gds of about {needed:.0f} per device (longer L) or "
                "gain boosting")
            out.score -= (gmin - est) / GAIN_SLACK_DB
        else:
            out.blockers.append(
                f"estimated {est:.0f} dB is far below dc_gain_db >= {gmin:g}; it "
                f"would need gm/gds of about {needed:.0f} per device")

    smin, _ = _limits(spec, "output_swing_v")
    if smin is not None:
        detail = (f"about {swing:.2f} V of swing, {top.out_stack} stacked "
                  f"overdrives below the rail, against output_swing_v >= {smin:g}")
        if swing >= smin:
            out.reasons.append(f"about {swing:.2f} V of swing meets output_swing_v "
                               f">= {smin:g}")
            out.score += min((swing - smin) / max(smin, 1e-3), 1.0)
        elif swing >= smin - slack:
            out.concerns.append(detail + "; marginal, needs smaller overdrives")
            out.score -= 0.5
        else:
            out.blockers.append(detail)

    if isinstance(cm_need, dict):
        short = []
        if want_lo is not None and want_lo < low:
            short.append((low - want_lo, f"down to {want_lo:g} V (reaches {low:.2f} V)"))
        if want_hi is not None and want_hi > high:
            short.append((want_hi - high, f"up to {want_hi:g} V (reaches {high:.2f} V)"))
        if not short:
            out.reasons.append(f"input range {low:.2f} to {high:.2f} V covers "
                               "the required common mode")
            out.score += 0.5
        else:
            text = "input common mode cannot go " + " or ".join(s for _, s in short)
            if max(gap for gap, _ in short) <= slack:
                out.concerns.append(text + "; marginal, within the estimate's "
                                    "uncertainty")
                out.score -= 0.5
            else:
                out.blockers.append(text)

    weights = {"noise": 0.0, "power": 0.0, "speed": 0.0}
    if "input_noise_v_rthz" in spec:
        weights["noise"] = 1.0
    if "power_w" in spec:
        weights["power"] = 1.0
    if "ugbw_hz" in spec:
        weights["speed"] = 1.0
    for merit, weight in weights.items():
        rating = getattr(top, merit)
        out.score += weight * (rating - 3) / 2
        if weight and rating >= 5:
            out.reasons.append(f"among the best structures for {merit}")
        elif weight and rating <= 2:
            out.concerns.append(f"one of the weaker structures for {merit}")
    return out


def _modifier(spec: dict, clocked: bool, offset_by_area: float) -> dict | None:
    _, omax = _limits(spec, "offset_v")
    if omax is None or omax >= offset_by_area:
        return None
    if clocked:
        return {
            "technique": "auto-zero",
            "why": f"offset_v <= {omax:g} is below what sizing alone gives "
                   f"cheaply (about {offset_by_area:g}), and the block is "
                   "clocked, so the offset can be sampled and stored each phase",
            "costs": "white noise folds back (kT/C); needs non-overlapping clocks",
        }
    return {
        "technique": "chopper",
        "why": f"offset_v <= {omax:g} is below what sizing alone gives "
               f"cheaply (about {offset_by_area:g}), and the block runs in "
               "continuous time, so offset and flicker noise are modulated away",
        "costs": "chopping ripple to filter; residual offset from charge "
                 "injection; signal bandwidth below half the chopping frequency",
    }


def rank_topologies(spec: dict, vdd: float, *, clocked: bool = False,
                    assumptions: dict | None = None, count: int = 3,
                    offset_by_area: float = OFFSET_BY_AREA_V) -> dict:
    """Rank the library against a block spec. Returns a plain dict.

    ``spec`` uses the same ``{metric: {"min": x, "max": y}}`` form as
    check_spec, plus ``input_cm_v: {"min": lo, "max": hi}`` for the required
    input common-mode range.
    """
    if vdd <= 0:
        raise ValueError("vdd must be a positive supply voltage")
    count = max(2, min(int(count), 3))
    a = dict(DEFAULT_ASSUMPTIONS)
    a.update({k: float(v) for k, v in (assumptions or {}).items()
              if k in DEFAULT_ASSUMPTIONS})
    ignored = sorted(k for k in spec if k not in KNOWN_METRICS)

    assessed = [_assess(top, spec, vdd, a) for top in LIBRARY]
    viable = sorted((x for x in assessed if x.viable),
                    key=lambda x: (-x.score, len(x.concerns), x.topology.key))
    rejected = [x for x in assessed if not x.viable]
    modifier = _modifier(spec, clocked, offset_by_area)

    candidates = []
    for rank, x in enumerate(viable[:count], start=1):
        entry = {
            "rank": rank,
            "topology": x.topology.key,
            "name": x.topology.name,
            "why": x.reasons or ["meets every hard limit given"],
            "concerns": x.concerns,
            "strengths": list(x.topology.strengths),
            "costs": list(x.topology.costs),
            "risks": list(x.topology.risks),
            "estimates": x.estimates,
            "verify_first": list(x.topology.verify_first),
        }
        if modifier:
            entry["add"] = modifier
        candidates.append(entry)

    if not candidates:
        headline = ("no structure in the library meets the hard limits at this "
                    "supply; revisit the spec, the supply or the assumptions")
    elif len(candidates) == 1:
        headline = ("only one structure meets the hard limits; the designer "
                    "may want to add another")
    else:
        headline = (f"{len(candidates)} candidates; the designer picks one or "
                    "adds their own, then records it with choose_topology")
    return {
        "headline": headline,
        "candidates": candidates,
        "rejected": [{"topology": x.topology.key, "name": x.topology.name,
                      "because": x.blockers, "estimates": x.estimates}
                     for x in rejected],
        "assumptions": {**a, "vdd": vdd, "clocked": clocked},
        "ignored_metrics": ignored,
        "note": ("First-order estimates from generic assumptions, not process "
                 "data. Override intrinsic_gain, vov and vth with the "
                 "designer's numbers, and confirm the choice in simulation."),
    }
