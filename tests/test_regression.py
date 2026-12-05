"""Regression testing for analog design.

The point is not to report differences -- that is easy and useless. It is to
separate the handful that matter from simulator noise, from known problems,
and from improvements, and then to say which design change caused the one
that matters.
"""

from __future__ import annotations

import pytest

from bifrost_mcp.regression import (
    DEFAULT_NOISE,
    Baseline,
    better_when_larger,
    classify,
    compare,
    diff_design,
    meets,
)

SPEC = {"dc_gain_db": {"min": 50}, "phase_margin_deg": {"min": 60},
        "power_w": {"max": 1e-3}}
BASE = Baseline(
    block="agent_scratch/ota_5t", label="golden",
    measurements={"dc_gain_db": 56.0, "phase_margin_deg": 68.0,
                  "ugbw_hz": 40e6, "power_w": 8e-4},
    spec=SPEC,
    design={"M1": {"w": "4u", "l": "120n"}, "M2": {"w": "4u", "l": "120n"},
            "M3": {"w": "8u", "l": "500n"}},
    when="2026-12-01T09:00:00")


def run(**over):
    base = dict(BASE.measurements)
    base.update(over)
    return base


# ------------------------------------------------------- what counts as worse
@pytest.mark.parametrize("metric", ["dc_gain_db", "ugbw_hz",
                                    "phase_margin_deg", "cmrr_db"])
def test_more_is_better_for_most_metrics(metric: str) -> None:
    assert better_when_larger(metric)


@pytest.mark.parametrize("metric", ["power_w", "thd_pct", "area_um2",
                                    "settling_time_s", "noise_out_vrms"])
def test_less_is_better_where_it_should_be(metric: str) -> None:
    """Power going up is a regression; gain going up is not."""
    assert not better_when_larger(metric)


# ----------------------------------------------------------------- the spec
@pytest.mark.parametrize("value,limits,expected", [
    (56.0, {"min": 50}, True),
    (48.0, {"min": 50}, False),
    (8e-4, {"max": 1e-3}, True),
    (2e-3, {"max": 1e-3}, False),
    (56.0, {}, None),
    (None, {"min": 50}, None),
])
def test_spec_limits(value, limits, expected) -> None:
    assert meets(value, limits) is expected


# ------------------------------------------------------------ noise vs news
def test_a_change_below_the_noise_floor_is_not_a_change() -> None:
    """A report that is mostly noise stops being read."""
    change = classify("dc_gain_db", 56.0, 56.1, SPEC["dc_gain_db"], DEFAULT_NOISE)
    assert change.direction == "unchanged" and change.severity == "low"


def test_crossing_a_spec_limit_is_the_worst_kind() -> None:
    change = classify("phase_margin_deg", 68.0, 52.0,
                      SPEC["phase_margin_deg"], DEFAULT_NOISE)
    assert change.severity == "high" and change.direction == "worse"
    assert "crossed its spec limit" in change.detail


def test_degrading_inside_spec_is_the_kind_worth_catching_early() -> None:
    """Margin being spent quietly is exactly what nobody notices."""
    change = classify("phase_margin_deg", 68.0, 61.0,
                      SPEC["phase_margin_deg"], DEFAULT_NOISE)
    assert change.severity == "medium" and change.direction == "worse"
    assert "margin is being spent quietly" in change.detail


def test_a_known_problem_is_not_reported_as_news() -> None:
    """Outside spec in both runs is a problem, but not a regression."""
    change = classify("dc_gain_db", 44.0, 43.0, SPEC["dc_gain_db"],
                      DEFAULT_NOISE)
    assert change.severity == "medium"
    assert "not news" in change.detail


def test_an_improvement_is_not_a_regression() -> None:
    change = classify("dc_gain_db", 56.0, 61.0, SPEC["dc_gain_db"],
                      DEFAULT_NOISE)
    assert change.direction == "better" and change.severity == "low"


def test_power_going_up_is_worse_even_though_the_number_is_bigger() -> None:
    change = classify("power_w", 8e-4, 9.5e-4, SPEC["power_w"], DEFAULT_NOISE)
    assert change.direction == "worse"


def test_a_metric_that_stopped_being_produced_is_not_a_pass() -> None:
    """The quiet failure: a measure errored and the run looks clean."""
    change = classify("ugbw_hz", 40e6, None, {}, DEFAULT_NOISE)
    assert change.severity == "high" and change.direction == "lost"


def test_a_new_metric_is_noted_not_judged() -> None:
    change = classify("cmrr_db", None, 72.0, {}, DEFAULT_NOISE)
    assert change.severity == "info" and change.direction == "appeared"


# -------------------------------------------------------- which change did it
def test_the_devices_that_moved_are_named() -> None:
    """"What broke" is half an answer; "and M1's length moved" is the half
    that saves an afternoon."""
    moved = diff_design(BASE.design,
                        {"M1": {"w": "4u", "l": "60n"},
                         "M2": {"w": "4u", "l": "120n"},
                         "M3": {"w": "8u", "l": "500n"}})
    assert moved == [{"instance": "M1", "parameter": "l",
                      "was": "120n", "now": "60n"}]


def test_added_and_removed_devices_are_reported() -> None:
    moved = diff_design({"M1": {"w": "4u"}}, {"M2": {"w": "2u"}})
    kinds = {m["instance"]: m["change"] for m in moved}
    assert kinds == {"M1": "removed", "M2": "added"}


def test_an_unchanged_design_shows_nothing() -> None:
    assert diff_design(BASE.design, dict(BASE.design)) == []


# ------------------------------------------------------------- the whole run
def test_a_clean_rerun_reports_no_regression() -> None:
    out = compare(BASE, run(), design_now=BASE.design)
    assert out["regressed"] is False
    assert "no regression" in out["verdict"]


def test_a_regression_leads_with_the_worst_metric_and_the_cause() -> None:
    out = compare(
        BASE, run(phase_margin_deg=52.0, dc_gain_db=62.0),
        design_now={"M1": {"w": "4u", "l": "60n"}, "M2": {"w": "4u", "l": "120n"},
                    "M3": {"w": "8u", "l": "500n"}})
    assert out["regressed"] is True
    assert "phase_margin_deg" in out["verdict"]
    assert "M1.l" in out["verdict"]
    assert out["changes"][0]["metric"] == "phase_margin_deg"
    assert out["design_changes"][0]["instance"] == "M1"


def test_the_gain_improving_does_not_hide_the_margin_falling() -> None:
    """The exact trade that goes unnoticed for three weeks."""
    out = compare(BASE, run(dc_gain_db=62.0, phase_margin_deg=52.0))
    severities = {c["metric"]: c["severity"] for c in out["changes"]}
    assert severities["phase_margin_deg"] == "high"
    assert out["regressed"]


def test_an_empty_run_is_not_silently_a_pass() -> None:
    out = compare(BASE, {})
    assert out["regressed"] is True
    assert all(c["direction"] == "lost" for c in out["changes"])


def test_the_noise_floor_is_reported_so_it_can_be_argued_with() -> None:
    out = compare(BASE, run(), noise=0.02)
    assert out["noise_floor_pct"] == 2.0


def test_a_tighter_spec_is_a_failure_and_not_a_regression() -> None:
    """Two different questions, and conflating them misreports both.

    Nothing moved: the measurement is what it always was. What changed is
    the limit it is being held to, so this fails the spec without having
    regressed, and the report has to say which.
    """
    tight = {"phase_margin_deg": {"min": 70}}
    out = compare(BASE, run(phase_margin_deg=68.0), spec=tight)
    assert out["regressed"] is False
    assert out["failing_spec"] == ["phase_margin_deg"]
    assert "outside spec" in out["verdict"]
