"""Regression testing for analog design.

Software teams would not work a day without it. Analog teams discover three
weeks later that the fix which bought 6 dB of gain cost 8 degrees of phase
margin, usually when somebody re-runs a bench for an unrelated reason.

Everything needed is already here: planned benches, generated OCEAN, results
that come back byte-exact, specs, and a ledger that knows which blocks are
verified. What was missing is a remembered **baseline** and a comparison that
says what moved.

Three things make this worth running rather than merely possible:

**A simulator has run-to-run variation.** Reporting every difference means
reporting noise, and a report that is mostly noise stops being read. Each
metric has a floor below which a change is not a change.

**A regression is not the same as a spec failure.** A metric can degrade
badly and stay inside spec -- that is the one worth catching early, because
it is margin quietly being spent. A metric can also sit outside spec in both
runs, which is a known problem and not news. The two are ranked differently.

**"What broke" is only half an answer.** The useful half is which change
broke it. A baseline records the design it was measured on, so a comparison
can say which devices moved since, and that turns a surprise into a
one-line explanation.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

JOURNAL_KIND = "regression_baseline"

#: Below this relative change, a metric is treated as unchanged. Analog
#: simulators are deterministic for a fixed netlist and solver, but netlists
#: get regenerated and tolerances get met differently.
DEFAULT_NOISE = 0.005          # 0.5 %

#: Metrics where a *larger* number is worse. Everything else is assumed
#: better when larger, which matches gain, bandwidth and margins.
LOWER_IS_BETTER = (
    "power_w", "area_um2", "thd_pct", "settling_time_s", "overshoot_pct",
    "noise_out_vrms", "noise_in_v_per_rthz", "offset_v", "current_a",
)


def better_when_larger(metric: str) -> bool:
    name = metric.lower()
    return not any(name.endswith(w) or name == w for w in LOWER_IS_BETTER)


@dataclass
class Baseline:
    """What a block measured, on what design, under what spec."""

    block: str
    label: str
    measurements: dict[str, float]
    spec: dict = field(default_factory=dict)
    design: dict[str, dict] = field(default_factory=dict)
    bench: str = ""
    when: str = ""
    note: str = ""
    #: The OCEAN script that measured it and the results table it writes,
    #: both on the design server. With both, run_regressions can measure the
    #: block again unattended.
    script: str = ""
    table: str = ""

    @property
    def rerunnable(self) -> bool:
        return bool(self.script and self.table)

    def as_dict(self) -> dict:
        return {"block": self.block, "label": self.label,
                "measurements": self.measurements, "spec": self.spec,
                "design": self.design, "bench": self.bench,
                "when": self.when, "note": self.note,
                "script": self.script, "table": self.table}


@dataclass
class Change:
    """One metric that moved, and how much that matters."""

    metric: str
    before: float | None
    after: float | None
    severity: str                 # high | medium | low | info
    direction: str                # better | worse | unchanged | appeared | lost
    detail: str = ""

    @property
    def delta(self) -> float | None:
        if self.before is None or self.after is None:
            return None
        return self.after - self.before

    @property
    def relative(self) -> float | None:
        if self.before in (None, 0) or self.after is None:
            return None
        return (self.after - self.before) / abs(self.before)

    def as_dict(self) -> dict:
        d = {"metric": self.metric, "before": self.before, "after": self.after,
             "severity": self.severity, "direction": self.direction,
             "detail": self.detail}
        if self.relative is not None:
            d["change_pct"] = round(self.relative * 100, 2)
        return d


def meets(value: float | None, limits: dict) -> bool | None:
    """Is *value* inside its spec? None when there is nothing to check."""
    if value is None or not limits:
        return None
    below = "min" in limits and value < limits["min"]
    above = "max" in limits and value > limits["max"]
    return not (below or above)


def classify(metric: str, before: float | None, after: float | None,
             limits: dict, noise: float) -> Change:
    """Rank one metric's movement."""
    if before is None and after is not None:
        return Change(metric, before, after, "info", "appeared",
                      "not in the baseline, so there is nothing to compare")
    if after is None:
        return Change(metric, before, after, "high", "lost",
                      "the baseline measured this and this run did not. A "
                      "metric that stopped being produced is not a pass.")

    was_ok, is_ok = meets(before, limits), meets(after, limits)
    if is_ok is False and was_ok is True:
        return Change(metric, before, after, "high", "worse",
                      f"crossed its spec limit: {limits}")
    if is_ok is False and was_ok is False:
        return Change(metric, before, after, "medium", "worse" if
                      _worse(metric, before, after) else "better",
                      "outside spec in both runs -- a known problem, not news, "
                      "but check it is not getting worse")
    if is_ok is True and was_ok is False:
        return Change(metric, before, after, "info", "better",
                      "now inside spec")

    rel = abs((after - before) / before) if before else None
    if rel is None or rel < noise:
        return Change(metric, before, after, "low", "unchanged",
                      f"within the {noise:.1%} noise floor")

    if _worse(metric, before, after):
        return Change(
            metric, before, after, "medium", "worse",
            "still inside spec, which is the kind worth catching early: "
            "margin is being spent quietly")
    return Change(metric, before, after, "low", "better", "improved")


def _worse(metric: str, before: float, after: float) -> bool:
    return after < before if better_when_larger(metric) else after > before


def diff_design(before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
    """Which devices changed between two design states.

    This is what turns "phase margin dropped" into "phase margin dropped and
    M1's length moved from 120n to 60n".
    """
    out = []
    for inst in sorted(set(before) | set(after)):
        was, now = before.get(inst), after.get(inst)
        if was is None:
            out.append({"instance": inst, "change": "added", "now": now})
            continue
        if now is None:
            out.append({"instance": inst, "change": "removed", "was": was})
            continue
        for param in sorted(set(was) | set(now)):
            if str(was.get(param)) != str(now.get(param)):
                out.append({"instance": inst, "parameter": param,
                            "was": was.get(param), "now": now.get(param)})
    return out


def compare(baseline: Baseline, current: dict[str, float],
            design_now: dict[str, dict] | None = None,
            noise: float = DEFAULT_NOISE,
            spec: dict | None = None) -> dict:
    """Compare a run against its baseline and say what moved, and why."""
    limits = spec or baseline.spec or {}
    metrics = sorted(set(baseline.measurements) | set(current))
    changes = [
        classify(m, baseline.measurements.get(m), current.get(m),
                 limits.get(m, {}), noise)
        for m in metrics
    ]
    rank = {"high": 0, "medium": 1, "low": 2, "info": 3}
    changes.sort(key=lambda c: (rank[c.severity], c.metric))

    moved = diff_design(baseline.design, design_now or {}) if design_now else []

    # A regression is something that got worse. A metric that stopped being
    # produced counts: a measure that errored leaves a run looking clean.
    regressions = [c for c in changes
                   if c.direction == "lost"
                   or (c.severity in ("high", "medium") and c.direction == "worse")]

    # Failing the spec is a different question, and conflating them misreports
    # a tightened spec as a regression when nothing moved at all.
    failing = [c.metric for c in changes
               if meets(c.after, limits.get(c.metric, {})) is False]

    return {
        "block": baseline.block,
        "baseline": baseline.label,
        "baseline_taken": baseline.when,
        "regressed": bool(regressions),
        "failing_spec": failing,
        "verdict": verdict(regressions, changes, moved, failing),
        "changes": [c.as_dict() for c in changes],
        "design_changes": moved,
        "noise_floor_pct": round(noise * 100, 2),
    }


def verdict(regressions: list[Change], changes: list[Change],
            moved: list[dict], failing: list[str] | None = None) -> str:
    failing = failing or []
    spec_note = (f" {len(failing)} metric(s) sit outside spec: "
                 f"{', '.join(failing[:4])}.") if failing else ""
    if not changes:
        return "nothing to compare: neither run produced a measurement"
    if not regressions:
        unchanged = all(c.direction in ("unchanged", "better", "info")
                        for c in changes)
        head = ("no regression; nothing moved beyond the noise floor"
                if unchanged else "no regression; some metrics improved")
        return head + spec_note

    worst = regressions[0]
    where = ""
    if moved:
        first = moved[0]
        named = first.get("instance", "something")
        param = first.get("parameter")
        where = (f" {len(moved)} device change(s) since the baseline, starting "
                 f"with {named}" + (f".{param}" if param else "") + ".")
    pct = f" by {abs(worst.relative) * 100:.1f}%" if worst.relative else ""
    return (f"{len(regressions)} metric(s) regressed. Worst: {worst.metric} "
            f"moved{pct} ({worst.detail}).{where}{spec_note}")


# ----------------------------------------------------------- persistence
def record(journal, baseline: Baseline) -> Baseline:
    journal.record(JOURNAL_KIND, block=baseline.block, label=baseline.label,
                   measurements=json.dumps(baseline.measurements),
                   spec=json.dumps(baseline.spec),
                   design=json.dumps(baseline.design),
                   bench=baseline.bench, note=baseline.note,
                   script=baseline.script, table=baseline.table)
    return baseline


def baselines_from_journal(journal, limit: int = 200000) -> list[Baseline]:
    out = []
    for line in journal.tail(limit):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") != JOURNAL_KIND:
            continue
        try:
            out.append(Baseline(
                block=str(entry.get("block", "")),
                label=str(entry.get("label", "")),
                measurements=json.loads(entry.get("measurements", "{}")),
                spec=json.loads(entry.get("spec", "{}")),
                design=json.loads(entry.get("design", "{}")),
                bench=str(entry.get("bench", "")),
                when=str(entry.get("t", "")),
                note=str(entry.get("note", "")),
                script=str(entry.get("script", "")),
                table=str(entry.get("table", "")),
            ))
        except ValueError:
            continue
    return out


def latest(baselines: list[Baseline], block: str,
           label: str = "") -> Baseline | None:
    """The most recent baseline for a block, optionally by label."""
    found = [b for b in baselines if b.block == block
             and (not label or b.label == label)]
    return found[-1] if found else None


def current(baselines: list[Baseline], label: str = "") -> list[Baseline]:
    """The latest baseline of each (block, label), in the order first taken.

    A baseline retaken later replaces the earlier one: the comparison is
    always against the most recent state the designer accepted.
    """
    out: dict[tuple[str, str], Baseline] = {}
    for b in baselines:
        if not label or b.label == label:
            out[(b.block, b.label)] = b
    return list(out.values())


def measured(table) -> dict[str, float] | None:
    """The values of a results table's first completed row, or None.

    A baseline is one run of a bench, so a re-run is compared on the same
    footing: its first completed row. None when no row completed, which a
    regression run reports as "could not run", never as unchanged.
    """
    for row in table.rows:
        if row.ok:
            return {k: v for k, v in row.metrics.items() if v is not None}
    return None


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")
