"""Reading Spectre results, and judging a change by its consequences.

schCheck tells you a schematic is wired up. It says nothing about whether the
circuit still works. Closing that loop is what turns an agent from something
that edits a design into something that can be held to a specification: make
a change, simulate, measure, compare against the spec, and say plainly whether
it got better or worse.

PSF ASCII is used rather than the binary format on purpose: it is text, so it
comes back through the exact pixel channel like anything else, and it needs no
Cadence libraries on the laptop.

A caveat worth stating plainly: these parsers are written against the
documented shape of PSF ASCII and tested against synthetic files. They have
not been run against output from every Spectre version. Check the first real
result you get by eye -- ``psf_summary`` prints enough to do that -- before
trusting a measurement loop with a design decision.
"""

from __future__ import annotations

import cmath
import math
import re
from dataclasses import dataclass, field

SECTIONS = ("HEADER", "TYPE", "SWEEP", "TRACE", "VALUE", "END")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_COMPLEX = re.compile(r"^\(\s*(\S+)\s+(\S+)\s*\)$")
_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


class PsfError(ValueError):
    """The file was not PSF ASCII, or not a shape we understand."""


@dataclass
class PsfData:
    header: dict[str, str] = field(default_factory=dict)
    sweep_name: str = ""
    sweep: list[float] = field(default_factory=list)
    traces: dict[str, list[complex | float]] = field(default_factory=dict)

    @property
    def points(self) -> int:
        return len(self.sweep)

    def trace(self, name: str) -> list[complex | float]:
        if name in self.traces:
            return self.traces[name]
        # Spectre decorates net names variously: /out, out, V(out).
        wanted = name.strip().lstrip("/").lower()
        for key, values in self.traces.items():
            if key.strip().lstrip("/").lower() == wanted:
                return values
        known = ", ".join(sorted(self.traces)[:10])
        raise PsfError(f"no trace named {name!r}; this file has: {known}")

    def summary(self) -> dict:
        return {
            "sweep": self.sweep_name,
            "points": self.points,
            "range": ([self.sweep[0], self.sweep[-1]] if self.sweep else []),
            "traces": sorted(self.traces),
            "header": {k: v for k, v in list(self.header.items())[:12]},
        }


def _value_token(token: str) -> complex | float | str:
    match = _COMPLEX.match(token)
    if match:
        return complex(float(match.group(1)), float(match.group(2)))
    if _NUMBER.match(token):
        return float(token)
    return token


def parse_psf_ascii(text: str) -> PsfData:
    """Parse a PSF ASCII result file into sweep points and traces."""
    data = PsfData()
    section = ""
    pending: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line in SECTIONS:
            section = line
            continue
        if section == "HEADER":
            names = _QUOTED.findall(line)
            if len(names) >= 2:
                data.header[names[0]] = names[1]
            elif len(names) == 1:
                rest = line.split('"' + names[0] + '"', 1)[1].strip()
                data.header[names[0]] = rest
            continue
        if section == "SWEEP":
            names = _QUOTED.findall(line)
            if names and not data.sweep_name:
                data.sweep_name = names[0]
            continue
        if section == "TRACE":
            names = _QUOTED.findall(line)
            for name in names[:1]:
                data.traces.setdefault(name, [])
            continue
        if section == "VALUE":
            names = _QUOTED.findall(line)
            if not names:
                pending.append(line)
                continue
            name = names[0]
            tail = line.split('"' + name + '"', 1)[1].strip()
            if not tail and pending:
                tail = pending.pop(0)
            if not tail:
                continue
            value = _value_token(tail)
            if isinstance(value, str):
                continue
            if name == data.sweep_name or (not data.sweep_name and not data.traces):
                data.sweep_name = data.sweep_name or name
                data.sweep.append(float(value.real if isinstance(value, complex)
                                        else value))
            else:
                data.traces.setdefault(name, []).append(value)
            continue
    if not data.sweep and not data.traces:
        raise PsfError(
            "no sweep points or traces found. Is this PSF ASCII? Spectre writes "
            "binary by default -- the analysis needs ?saveFormat 'psfascii, or "
            "psf -i in.psf -o out.psf to convert."
        )
    return data


# -- measurements -----------------------------------------------------------
def _magnitude(value: complex | float) -> float:
    return abs(value) if isinstance(value, complex) else abs(float(value))


def _phase_deg(value: complex | float) -> float:
    if isinstance(value, complex):
        return math.degrees(cmath.phase(value))
    return 0.0 if value >= 0 else -180.0


def _interp_log_x(x0: float, y0: float, x1: float, y1: float, target: float) -> float:
    """Where a line through two points crosses *target*, in log-x."""
    if y1 == y0:
        return x1
    if x0 <= 0 or x1 <= 0:
        fraction = (target - y0) / (y1 - y0)
        return x0 + fraction * (x1 - x0)
    fraction = (target - y0) / (y1 - y0)
    return math.exp(math.log(x0) + fraction * (math.log(x1) - math.log(x0)))


@dataclass
class AcMeasurements:
    dc_gain_db: float | None = None
    ugbw_hz: float | None = None
    phase_margin_deg: float | None = None
    gain_margin_db: float | None = None
    bandwidth_3db_hz: float | None = None
    peak_gain_db: float | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        payload = {
            k: (round(v, 6) if isinstance(v, float) else v)
            for k, v in self.__dict__.items() if k != "notes" and v is not None
        }
        if self.notes:
            payload["notes"] = self.notes
        return payload


def measure_ac(data: PsfData, trace: str) -> AcMeasurements:
    """Gain, bandwidth and stability margins from an AC sweep.

    The loop is assumed to be measured as a transfer function whose magnitude
    falls through unity once. A response that never crosses unity, or crosses
    several times, is reported as such rather than guessed at -- a phase margin
    quoted from the wrong crossing is worse than no number.
    """
    values = data.trace(trace)
    freqs = data.sweep
    result = AcMeasurements()
    if len(values) != len(freqs):
        result.notes.append(
            f"trace has {len(values)} points but the sweep has {len(freqs)}; "
            "measurements use the overlap"
        )
    n = min(len(values), len(freqs))
    if n < 2:
        result.notes.append("not enough points to measure anything")
        return result

    mags = [_magnitude(values[i]) for i in range(n)]
    phases = [_phase_deg(values[i]) for i in range(n)]
    db = [20 * math.log10(m) if m > 0 else float("-inf") for m in mags]

    result.dc_gain_db = db[0]
    result.peak_gain_db = max(db)

    # -3 dB bandwidth, relative to the low-frequency gain.
    target = db[0] - 3.0
    for i in range(1, n):
        if db[i - 1] >= target >= db[i]:
            result.bandwidth_3db_hz = _interp_log_x(
                freqs[i - 1], db[i - 1], freqs[i], db[i], target
            )
            break

    # Unity-gain crossings.
    crossings = [
        i for i in range(1, n)
        if (mags[i - 1] - 1.0) * (mags[i] - 1.0) < 0
    ]
    if not crossings:
        result.notes.append(
            "the magnitude never crosses unity in this sweep, so there is no "
            "UGBW or phase margin to report. Extend the frequency range."
        )
        return result
    if len(crossings) > 1:
        result.notes.append(
            f"the magnitude crosses unity {len(crossings)} times; the last "
            "crossing was used. Check the response by eye before trusting the "
            "phase margin."
        )
    i = crossings[-1]
    result.ugbw_hz = _interp_log_x(freqs[i - 1], db[i - 1], freqs[i], db[i], 0.0)
    fraction = 0.0
    if db[i] != db[i - 1]:
        fraction = (0.0 - db[i - 1]) / (db[i] - db[i - 1])
    phase_at_ugbw = phases[i - 1] + fraction * (phases[i] - phases[i - 1])
    result.phase_margin_deg = 180.0 + phase_at_ugbw

    # Gain margin: gain where the phase passes -180 degrees.
    for j in range(1, n):
        if (phases[j - 1] + 180.0) * (phases[j] + 180.0) < 0:
            share = (-180.0 - phases[j - 1]) / (phases[j] - phases[j - 1])
            result.gain_margin_db = -(db[j - 1] + share * (db[j] - db[j - 1]))
            break
    return result


# -- specifications ---------------------------------------------------------
@dataclass
class SpecResult:
    metric: str
    value: float | None
    status: str                      # pass | fail | missing
    limit: str = ""
    margin: float | None = None

    def as_dict(self) -> dict:
        payload = {"metric": self.metric, "value": self.value,
                   "status": self.status, "limit": self.limit}
        if self.margin is not None:
            payload["margin"] = round(self.margin, 6)
        return payload


def check_spec(measured: dict[str, float | None], spec: dict[str, dict]) -> dict:
    """Compare measurements against ``{metric: {min: .., max: ..}}``."""
    results: list[SpecResult] = []
    for metric, limits in spec.items():
        value = measured.get(metric)
        if value is None:
            results.append(SpecResult(metric, None, "missing",
                                      _limit_text(limits)))
            continue
        low, high = limits.get("min"), limits.get("max")
        ok = True
        margin = None
        if low is not None:
            ok = ok and value >= low
            margin = value - low
        if high is not None:
            ok = ok and value <= high
            upper = high - value
            margin = upper if margin is None else min(margin, upper)
        results.append(SpecResult(metric, value, "pass" if ok else "fail",
                                  _limit_text(limits), margin))
    failed = [r for r in results if r.status == "fail"]
    missing = [r for r in results if r.status == "missing"]
    return {
        "pass": not failed and not missing,
        "failed": [r.metric for r in failed],
        "missing": [r.metric for r in missing],
        "results": [r.as_dict() for r in results],
        "headline": (
            "all specs met" if not failed and not missing else
            f"{len(failed)} spec(s) failed"
            + (f", {len(missing)} not measured" if missing else "")
        ),
    }


def _limit_text(limits: dict) -> str:
    low, high = limits.get("min"), limits.get("max")
    if low is not None and high is not None:
        return f"{low} .. {high}"
    if low is not None:
        return f">= {low}"
    if high is not None:
        return f"<= {high}"
    return "no limit"


def compare_runs(before: dict, after: dict, spec: dict | None = None) -> dict:
    """Did a change make things better or worse? Per metric, and overall."""
    rows = []
    better = worse = 0
    for metric in sorted(set(before) | set(after)):
        old, new = before.get(metric), after.get(metric)
        if old is None or new is None:
            rows.append({"metric": metric, "before": old, "after": new,
                         "verdict": "not comparable"})
            continue
        delta = new - old
        direction = _preferred_direction(metric, spec)
        if abs(delta) <= abs(old) * 1e-6:
            verdict = "unchanged"
        elif (delta > 0) == (direction == "higher"):
            verdict = "better"
            better += 1
        else:
            verdict = "worse"
            worse += 1
        rows.append({"metric": metric, "before": old, "after": new,
                     "delta": delta, "verdict": verdict})
    return {
        "rows": rows, "better": better, "worse": worse,
        "headline": (
            f"{better} metric(s) improved, {worse} regressed"
            if (better or worse) else "no measurable change"
        ),
    }


#: Which way is good, for the metrics this module produces.
_HIGHER_IS_BETTER = {
    "dc_gain_db", "ugbw_hz", "phase_margin_deg", "gain_margin_db",
    "bandwidth_3db_hz", "peak_gain_db",
}


def _preferred_direction(metric: str, spec: dict | None) -> str:
    if spec and metric in spec:
        limits = spec[metric]
        if limits.get("min") is not None and limits.get("max") is None:
            return "higher"
        if limits.get("max") is not None and limits.get("min") is None:
            return "lower"
    return "higher" if metric in _HIGHER_IS_BETTER else "lower"
