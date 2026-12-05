"""Verify up: which tier each block has passed, and what it stands on.

The flow verifies upward, cheapest tier first, so that when something fails
the search is one tier and not the whole design. That only works if the
order is kept: a block passing in context above an operating point nobody
checked is luck, and a failure there cannot be located. This module keeps
the record that makes the order checkable.

Every result comes from the tool that produced it (``source="tool"``) or
from the designer's own statement (``source="designer"``: accepting a
finding as deliberate, or a check they ran by hand). Nothing is inferred.
The record is the session journal itself, so it survives a restart and
appears in the audit report.

The top tier, integration, compares the assembled system with the
designer's system model: the numbers their behavioural model predicts, each
with the tolerance they allow. A difference is located by the ledger: blocks
not yet verified in context are the first suspects; if all are, the
interfaces are.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

#: The tiers, cheapest first, with the tools that produce each one's results.
TIERS = ("checks", "operating_point", "block_alone", "block_in_context",
         "layout", "integration")
TIER_TOOLS = {
    "checks": "review_schematic(lib, cell, block=...)",
    "operating_point": "check_operating_point(path, lib, cell, block=...)",
    "block_alone": "read_sim_table(path, spec, block=...) on the ideal bench",
    "block_in_context": ("the real-tier bench, then summarise_corners(path, spec, "
                         "block=...) and summarise_monte_carlo(path, spec, "
                         "min_yield=..., block=...)"),
    "layout": ("drc_run then read_drc(run_dir, block=...), lvs_run then "
               "read_lvs(run_dir, block=...)"),
    "integration": "compare_to_model(model, path=..., system=..., blocks=[...])",
}
#: What a tier should contain before it is taken as covered.
EXPECTED_CHECKS = {"block_in_context": ("pvt", "monte_carlo"),
                   "layout": ("drc", "lvs")}
STATUSES = ("pass", "fail", "open", "incomplete", "accepted")
#: Statuses that count as the check being cleared.
CLEARED = ("pass", "accepted")
#: What the designer may record by statement.
DESIGNER_STATUSES = ("accepted", "pass", "fail")
JOURNAL_KIND = "tier_result"


class TierError(ValueError):
    """A request the ledger cannot honour as asked."""


@dataclass
class TierResult:
    block: str
    tier: str
    check: str
    status: str
    evidence: str = ""
    detail: str = ""
    source: str = "tool"
    when: str = ""

    def as_dict(self) -> dict:
        out = {"check": self.check, "status": self.status, "source": self.source}
        for key in ("evidence", "detail", "when"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        return out


def make_result(block: str, tier: str, check: str, status: str, *,
                evidence: str = "", detail: str = "",
                source: str = "tool") -> TierResult:
    if not block or not block.strip():
        raise TierError("name the block, e.g. its lib/cell")
    if tier not in TIERS:
        raise TierError(f"tier must be one of {TIERS}")
    if status not in STATUSES:
        raise TierError(f"status must be one of {STATUSES}")
    if not check:
        raise TierError("name the check")
    return TierResult(block.strip(), tier, check, status, evidence, detail, source)


def record(journal, result: TierResult) -> TierResult:
    journal.record(JOURNAL_KIND, block=result.block, tier=result.tier,
                   check=result.check, status=result.status,
                   evidence=result.evidence, detail=result.detail,
                   source=result.source)
    return result


def results_from_journal(journal, limit: int = 200000) -> list[TierResult]:
    out = []
    for line in journal.tail(limit):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") != JOURNAL_KIND:
            continue
        if entry.get("tier") not in TIERS or entry.get("status") not in STATUSES:
            continue
        out.append(TierResult(
            block=str(entry.get("block", "")), tier=entry["tier"],
            check=str(entry.get("check", "")), status=entry["status"],
            evidence=str(entry.get("evidence", "")),
            detail=str(entry.get("detail", "")),
            source=str(entry.get("source", "tool")), when=str(entry.get("t", ""))))
    return out


def _tier_status(latest: list[TierResult]) -> str:
    if not latest:
        return "not run"
    statuses = {r.status for r in latest}
    for status in ("fail", "incomplete", "open"):
        if status in statuses:
            return status
    return "pass"


def block_status(results: list[TierResult], block: str) -> dict:
    """Each tier's state for one block, how far it is verified, and what next."""
    mine = [r for r in results if r.block == block]
    latest: dict[tuple[str, str], TierResult] = {}
    for result in mine:
        latest[(result.tier, result.check)] = result   # the newest one wins
    if mine and all(r.tier == "integration" for r in mine):
        # A system: its lower tiers are its blocks, each with its own record.
        checks = list(latest.values())
        status = _tier_status(checks)
        return {"block": block, "kind": "system",
                "verified_up_to": "integration" if status == "pass" else "nothing yet",
                "tiers": {"integration": {"status": status,
                                          "checks": [r.as_dict() for r in checks]}},
                "warnings": [],
                "next": None if status == "pass" else
                {"tier": "integration", "status": status,
                 "how": TIER_TOOLS["integration"]}}
    tiers = {}
    for tier in TIERS:
        checks = [r for (t, _), r in latest.items() if t == tier]
        entry = {"status": _tier_status(checks),
                 "checks": [r.as_dict() for r in checks]}
        expected = EXPECTED_CHECKS.get(tier, ())
        missing = [c for c in expected if c not in {r.check for r in checks}]
        if checks and missing:
            entry["not_yet_run"] = missing
            if entry["status"] == "pass":
                entry["status"] = "incomplete"
        tiers[tier] = entry

    verified_up_to = None
    for tier in TIERS:
        if tiers[tier]["status"] != "pass":
            break
        verified_up_to = tier
    following = TIERS.index(verified_up_to) + 1 if verified_up_to else 0
    next_tier = TIERS[following] if following < len(TIERS) else None

    warnings = []
    for i, tier in enumerate(TIERS):
        if tiers[tier]["status"] == "not run" or i <= following:
            continue
        below = TIERS[following]
        warnings.append(
            f"{tier} has results, but {below} is {tiers[below]['status']}: a "
            f"pass at {tier} stands on nothing checked, and a failure there "
            f"cannot be located. Clear {below} first")
    for tier, entry in tiers.items():
        for check in entry["checks"]:
            if (tier == "block_in_context"
                    and "bench_tier=ideal" in check.get("detail", "")):
                warnings.append(
                    f"{check['check']} ran on the ideal bench: those are the "
                    "corners of the block alone. In context means the real tier")
    out = {"block": block, "verified_up_to": verified_up_to or "nothing yet",
           "tiers": tiers, "warnings": warnings}
    if next_tier:
        out["next"] = {"tier": next_tier, "status": tiers[next_tier]["status"],
                       "how": TIER_TOOLS[next_tier]}
    else:
        out["next"] = None
    return out


def all_blocks(results: list[TierResult]) -> list[str]:
    seen: list[str] = []
    for result in results:
        if result.block not in seen:
            seen.append(result.block)
    return seen


# -- integration against the system model -------------------------------------
def compare_to_model(measured: dict[str, float | None], model: dict) -> dict:
    """Each system-level number against what the system model predicts.

    ``model`` is {metric: {"expected": x, "tolerance": abs}} or with
    "tolerance_pct". The numbers and the tolerances are the designer's; a
    metric without a tolerance is refused rather than given one.
    """
    if not model:
        raise TierError("give the system model's numbers: {metric: {expected, "
                        "tolerance or tolerance_pct}}")
    metrics = {}
    for metric, entry in model.items():
        expected = entry.get("expected") if isinstance(entry, dict) else None
        if isinstance(expected, bool) or not isinstance(expected, (int, float)):
            raise TierError(f"{metric}: give the model's expected value as a number")
        expected = float(entry["expected"])
        if isinstance(entry.get("tolerance"), (int, float)):
            allowed = abs(float(entry["tolerance"]))
        elif isinstance(entry.get("tolerance_pct"), (int, float)):
            allowed = abs(expected) * abs(float(entry["tolerance_pct"])) / 100
        else:
            raise TierError(f"{metric}: give the tolerance the system allows "
                            "(tolerance, or tolerance_pct); none is assumed")
        value = measured.get(metric)
        row = {"expected": expected, "allowed": allowed}
        if value is None:
            row["status"] = "not measured"
        else:
            error = value - expected
            row.update(measured=value, error=error,
                       status="within" if abs(error) <= allowed else "outside")
            if expected:
                row["error_pct"] = 100 * error / abs(expected)
        metrics[metric] = row
    outside = [m for m, r in metrics.items() if r["status"] == "outside"]
    missing = [m for m, r in metrics.items() if r["status"] == "not measured"]
    status = "fail" if outside else ("incomplete" if missing else "pass")
    return {"status": status, "metrics": metrics, "outside": outside,
            "not_measured": missing}


def locate(outside: list[str], blocks: dict[str, dict]) -> list[str]:
    """Where to look first when the system disagrees with its model."""
    if not outside:
        return []

    def reached(status: dict) -> int:
        tier = status["verified_up_to"]
        return TIERS.index(tier) if tier in TIERS else -1

    unverified = [name for name, status in blocks.items()
                  if reached(status) < TIERS.index("block_in_context")]
    if unverified:
        return [(f"first suspects: {', '.join(unverified)}, not yet verified in "
                 "context. Take each up its tiers before debugging the system"),
                "fix at the lowest tier that is wrong, then resume from there"]
    if blocks:
        return [("every listed block passed in context, so look at the "
                 "interfaces: loads, supplies and references the real-tier "
                 "benches did not include, and where the system model's "
                 "per-block assumptions differ from each block's in-context "
                 "numbers"),
                "then check the model itself: a disagreement can be the model's"]
    return [("name the blocks (blocks=[...]) so the ledger can say which are "
             "verified and where to look first")]
