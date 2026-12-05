"""Reading Spectre results, and judging a change by what it did to the circuit."""

from __future__ import annotations

import math

import pytest

from bifrost_mcp.psf import (
    PsfError,
    check_spec,
    compare_runs,
    measure_ac,
    parse_psf_ascii,
)

FREQS = [10 ** (i / 40) for i in range(361)]       # 1 Hz .. 1 GHz


def make_psf(freqs, transfer, name="/out") -> str:
    lines = ["HEADER", '"PSFversion" "1.00"', '"simulator" "spectre"',
             '"analysis type" "ac"', "TYPE", '"sweep" FLOAT DOUBLE',
             "SWEEP", '"freq" "sweep"', "TRACE", f'"{name}" "V"', "VALUE"]
    for f in freqs:
        h = transfer(f)
        lines += [f'"freq" {f:.10e}', f'"{name}" ({h.real:.10e} {h.imag:.10e})']
    return "\n".join(lines + ["END"])


def single_pole(a0=1000.0, fp=1e3):
    return lambda f: a0 / (1 + 1j * f / fp)


def two_pole(a0=1000.0, fp1=1e3, fp2=2e6):
    return lambda f: a0 / ((1 + 1j * f / fp1) * (1 + 1j * f / fp2))


# -- parsing ----------------------------------------------------------------
def test_a_psf_file_parses_into_sweep_and_traces() -> None:
    data = parse_psf_ascii(make_psf(FREQS, single_pole()))
    assert data.sweep_name == "freq"
    assert data.points == len(FREQS)
    assert list(data.traces) == ["/out"]
    assert len(data.traces["/out"]) == len(FREQS)
    assert data.header["simulator"] == "spectre"


def test_trace_names_are_matched_leniently() -> None:
    """Spectre decorates net names differently depending on the testbench."""
    data = parse_psf_ascii(make_psf(FREQS[:5], single_pole(), name="/out"))
    assert data.trace("out") is data.trace("/out")
    assert data.trace("OUT") is data.trace("/out")


def test_an_unknown_trace_says_what_is_available() -> None:
    data = parse_psf_ascii(make_psf(FREQS[:5], single_pole()))
    with pytest.raises(PsfError, match="/out"):
        data.trace("nonexistent")


def test_real_valued_traces_parse_too() -> None:
    text = "\n".join([
        "HEADER", '"PSFversion" "1.00"', "SWEEP", '"time" "sweep"',
        "TRACE", '"/vout" "V"', "VALUE",
        '"time" 0.0', '"/vout" 1.5',
        '"time" 1e-9', '"/vout" 1.4',
        "END",
    ])
    data = parse_psf_ascii(text)
    assert data.sweep == [0.0, 1e-9]
    assert data.traces["/vout"] == [1.5, 1.4]


def test_something_that_is_not_psf_is_refused_with_advice() -> None:
    with pytest.raises(PsfError, match="psfascii"):
        parse_psf_ascii("this is a log file, not a result\nERROR: convergence\n")


# -- measurements, checked against analytic answers -------------------------
def test_a_single_pole_measures_exactly_as_theory_says() -> None:
    data = parse_psf_ascii(make_psf(FREQS, single_pole(a0=1000.0, fp=1e3)))
    m = measure_ac(data, "out")
    assert m.dc_gain_db == pytest.approx(60.0, abs=0.01)
    assert m.bandwidth_3db_hz == pytest.approx(1e3, rel=0.03)
    assert m.ugbw_hz == pytest.approx(1e6, rel=0.02)      # A0 * fp
    assert m.phase_margin_deg == pytest.approx(90.0, abs=1.5)


def test_a_second_pole_eats_phase_margin_by_the_right_amount() -> None:
    data = parse_psf_ascii(make_psf(FREQS, two_pole(fp2=2e6)))
    m = measure_ac(data, "out")
    expected = 90 - math.degrees(math.atan(m.ugbw_hz / 2e6))
    assert m.phase_margin_deg == pytest.approx(expected, abs=2.0)
    assert m.phase_margin_deg < 70


def test_a_closer_second_pole_gives_less_margin() -> None:
    far = measure_ac(parse_psf_ascii(make_psf(FREQS, two_pole(fp2=1e7))), "out")
    near = measure_ac(parse_psf_ascii(make_psf(FREQS, two_pole(fp2=5e5))), "out")
    assert near.phase_margin_deg < far.phase_margin_deg


def test_a_response_that_never_reaches_unity_reports_no_margin() -> None:
    """Better no number than a phase margin quoted from the wrong crossing."""
    data = parse_psf_ascii(make_psf(FREQS, single_pole(a0=0.5)))
    m = measure_ac(data, "out")
    assert m.ugbw_hz is None and m.phase_margin_deg is None
    assert any("never crosses unity" in n for n in m.notes)
    assert m.dc_gain_db is not None          # what can be measured still is


def test_too_few_points_is_said_rather_than_guessed() -> None:
    data = parse_psf_ascii(make_psf(FREQS[:1], single_pole()))
    m = measure_ac(data, "out")
    assert m.notes and "not enough points" in m.notes[0]


# -- specifications ---------------------------------------------------------
def test_a_spec_that_is_met_passes() -> None:
    m = measure_ac(parse_psf_ascii(make_psf(FREQS, two_pole())), "out").as_dict()
    result = check_spec(m, {"dc_gain_db": {"min": 55},
                            "phase_margin_deg": {"min": 60}})
    assert result["pass"] and result["headline"] == "all specs met"


def test_a_spec_that_is_missed_names_the_metric() -> None:
    m = measure_ac(parse_psf_ascii(make_psf(FREQS, two_pole())), "out").as_dict()
    result = check_spec(m, {"ugbw_hz": {"min": 5e6}})
    assert not result["pass"] and result["failed"] == ["ugbw_hz"]
    assert result["results"][0]["limit"] == ">= 5000000.0"


def test_a_metric_that_was_not_measured_is_missing_not_failing() -> None:
    result = check_spec({"dc_gain_db": 60.0}, {"slew_rate": {"min": 1.0}})
    assert result["missing"] == ["slew_rate"]
    assert not result["pass"]
    assert "not measured" in result["headline"]


def test_a_two_sided_limit_reports_the_tighter_margin() -> None:
    result = check_spec({"vout": 1.0}, {"vout": {"min": 0.9, "max": 1.5}})
    assert result["pass"]
    assert result["results"][0]["margin"] == pytest.approx(0.1)


# -- did the change help? ---------------------------------------------------
def test_a_better_run_is_reported_as_better() -> None:
    before = {"dc_gain_db": 55.0, "phase_margin_deg": 50.0}
    after = {"dc_gain_db": 62.0, "phase_margin_deg": 65.0}
    out = compare_runs(before, after)
    assert out["better"] == 2 and out["worse"] == 0
    assert all(r["verdict"] == "better" for r in out["rows"])


def test_a_regression_is_reported_as_worse() -> None:
    out = compare_runs({"phase_margin_deg": 65.0}, {"phase_margin_deg": 42.0})
    assert out["worse"] == 1
    assert out["rows"][0]["verdict"] == "worse"
    assert out["rows"][0]["delta"] == pytest.approx(-23.0)


def test_a_trade_is_reported_as_both() -> None:
    """More gain, less margin: the usual analog trade, stated as such."""
    out = compare_runs({"dc_gain_db": 55.0, "phase_margin_deg": 70.0},
                       {"dc_gain_db": 65.0, "phase_margin_deg": 55.0})
    assert out["better"] == 1 and out["worse"] == 1
    assert "1 metric(s) improved, 1 regressed" == out["headline"]


def test_the_spec_decides_which_way_is_better_for_unknown_metrics() -> None:
    spec = {"input_offset_v": {"max": 1e-3}}       # lower is better
    out = compare_runs({"input_offset_v": 2e-3}, {"input_offset_v": 5e-4}, spec)
    assert out["rows"][0]["verdict"] == "better"


def test_an_unmeasurable_metric_is_not_counted_either_way() -> None:
    out = compare_runs({"a": 1.0}, {"b": 2.0})
    assert out["better"] == 0 and out["worse"] == 0
    assert all(r["verdict"] == "not comparable" for r in out["rows"])
