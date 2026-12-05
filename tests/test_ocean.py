"""Generated OCEAN scripts, and the results table they write."""

from __future__ import annotations

import math

import pytest
from bifrost_mcp.ocean import (
    OceanError,
    Run,
    build_measures,
    fmt,
    parse_table,
    render_script,
)
from bifrost_mcp.skillcheck import check

AC = {"ac": {"start": 1, "stop": 1e10, "dec": 20}}
TRAN = {"tran": {"stop": 1e-6}}


# ---------------------------------------------------------------- numbers
@pytest.mark.parametrize("value, text", [
    (0, "0"), (0.9, "0.9"), (0.45, "0.45"), (27, "27"), (-40, "-40"),
    (20e-6, "20u"), (1e-12, "1p"), (2.5e-11, "25p"), (1e-9, "1n"),
    (5e-4, "500u"), (3e-15, "3f"), (1e4, "10k"), (1e10, "1e+10"), (1e6, "1e+06"),
])
def test_numbers_are_written_the_way_spectre_reads_them(value, text) -> None:
    assert fmt(value) == text


def test_mega_is_never_a_bare_m() -> None:
    """A bare M is milli to Spectre and mega to some CDF forms."""
    assert "M" not in fmt(2.2e6) and "m" not in fmt(2.2e6).replace("e", "")


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, "1u", None])
def test_non_numbers_are_refused(bad) -> None:
    with pytest.raises(OceanError):
        fmt(bad)


# ----------------------------------------------------------- measurements
def test_gains_are_normalised_by_the_ac_drive() -> None:
    (one,) = build_measures([{"metric": "dc_gain_db", "net": "out"}], AC)
    assert one.expr == 'value(dB20(VF("/out")) 1)'
    (half,) = build_measures([{"metric": "dc_gain_db", "net": "out"}], AC,
                             ac_drive=0.5)
    assert "/ 0.5" in half.expr


def test_a_differential_output_is_measured_as_a_difference() -> None:
    (m,) = build_measures([{"metric": "ugbw_hz", "net": "outp", "ref": "outn"}], AC)
    assert 'VF("/outp") - VF("/outn")' in m.expr
    assert '"falling"' in m.expr


def test_a_metric_without_its_analysis_is_refused() -> None:
    with pytest.raises(OceanError, match="needs a ac analysis"):
        build_measures([{"metric": "phase_margin_deg", "net": "out"}], TRAN)


def test_ac_metrics_need_ac_drive() -> None:
    with pytest.raises(OceanError, match="AC drive"):
        build_measures([{"metric": "dc_gain_db", "net": "out"}], AC, ac_drive=0)


def test_a_settling_read_carries_its_span() -> None:
    span, value = build_measures(
        [{"metric": "final_value_v", "net": "out", "tolerance": 1e-4}], TRAN)
    assert span.name == "final_value_v__span"
    assert "ymax(clip(" in span.expr and "900n 1u" in span.expr
    assert value.settle_span == span.name and value.settle_tol == 1e-4


def test_supply_current_needs_a_source() -> None:
    with pytest.raises(OceanError, match="source"):
        build_measures([{"metric": "supply_current_a"}], {"dc": {}})
    (m,) = build_measures([{"metric": "supply_current_a", "source": "VS_VDD"}],
                          {"dc": {}})
    assert m.expr == 'abs(IDC("/VS_VDD/PLUS"))'


@pytest.mark.parametrize("request_", [
    {"metric": "slew"},
    {"name": "bad name", "expr": "1"},
    {"metric": "dc_gain_db", "net": "out; system(\"rm\")"},
])
def test_bad_requests_are_refused(request_) -> None:
    with pytest.raises(OceanError):
        build_measures([request_], AC)


def test_a_name_used_twice_is_refused() -> None:
    with pytest.raises(OceanError, match="twice"):
        build_measures([{"metric": "dc_gain_db", "net": "a"},
                        {"metric": "dc_gain_db", "net": "b"}], AC)


# ----------------------------------------------------------------- scripts
def script(**overrides) -> str:
    analyses = {"dc": {"saveOppoint": True}, **AC, **TRAN}
    measures = build_measures([
        {"metric": "dc_gain_db", "net": "out"},
        {"metric": "final_value_v", "net": "out"},
        {"name": "slew", "expr": 'slewRate(VT("/out") 0.1 nil 0.9 nil 10 90)'},
    ], analyses)
    args = dict(lib="agent_scratch", cell="ota_tb", analyses=analyses,
                measures=measures, runs=[Run("nominal", temp=27)],
                results_dir="~/.bifrost/sim/ota_tb/nominal",
                table_path="~/.bifrost/sim/ota_tb/nominal.txt",
                saves=["/VS_VDD/PLUS"], supplies={"i_VS_VDD": "v_VDD"})
    args.update(overrides)
    return render_script(**args)


def test_the_script_passes_the_skill_checks() -> None:
    report = check(script())
    assert report.ok, report.render()


def test_the_script_sets_up_once_and_runs_each_corner() -> None:
    runs = [Run("tt_27", temp=27, model_files=[("/m/models.scs", "tt")]),
            Run("ss_125", temp=125, model_files=[("/m/models.scs", "ss")],
                desvars={"vdd": 0.81})]
    text = script(runs=runs)
    assert text.count('design( "agent_scratch" "ota_tb" "schematic" )') == 1
    assert text.count("agRun(") == 2 + 1          # the definition plus two calls
    assert 'modelFile( list("/m/models.scs" "ss") )' in text
    assert 'desVar( "vdd" 0.81 )' in text
    assert "temp( 125 )" in text
    assert 'AGEND rows=%d\\n" 2' in text


def test_measure_expressions_travel_as_strings() -> None:
    """evalstring, so infix forms and the designer's own expressions both work."""
    text = script()
    assert 'list("slew" "slewRate(VT(\\"/out\\") 0.1 nil 0.9 nil 10 90)")' in text
    assert "evalstring(expr)" in text


def test_the_header_makes_the_table_self_describing() -> None:
    text = script()
    assert "settle=final_value_v:0.001" in text
    assert "supplies=i_VS_VDD:v_VDD" in text
    assert "tags=temp" in text


def test_each_row_says_which_corner_it_was() -> None:
    text = script(runs=[Run("ss_125", temp=125, desvars={"v_VDD": 0.81},
                            tags={"process": "ss"})])
    assert 'agRun( agPort "ss_125" "process=ss temp=125 v_VDD=0.81" )' in text
    assert "tags=process,temp,v_VDD" in text


def test_every_run_and_measure_is_guarded() -> None:
    text = script()
    assert "ok = errset(run() nil)" in text
    assert "status=error" in text
    assert "=nan" in text


@pytest.mark.parametrize("runs", [[], [Run("a b")], [Run("x"), Run("x")]])
def test_bad_runs_are_refused(runs) -> None:
    with pytest.raises(OceanError):
        script(runs=runs)


# ------------------------------------------------------------ the table
TABLE = """\
AGRES v=1 bench=agent_scratch/ota_tb settle=final_value_v:0.001 supplies=i_VS_VDD:v_VDD tags=process,temp,v_VDD
ROW run=tt_27 status=ok process=tt temp=27 v_VDD=0.9 dc_gain_db=52.1 i_VS_VDD=1e-4 final_value_v__span=0.0001 final_value_v=0.45
ROW run=ss_125 status=ok process=ss temp=125 v_VDD=0.81 dc_gain_db=nan i_VS_VDD=1e-4 final_value_v__span=0.02 final_value_v=0.44
ROW run=ff_m40 status=error
AGEND rows=3
"""


def test_rows_metrics_and_failures() -> None:
    table = parse_table(TABLE)
    assert table.complete and table.bench == "agent_scratch/ota_tb"
    tt, ss, ff = table.rows
    assert tt.metrics == {"dc_gain_db": 52.1, "i_VS_VDD": 1e-4,
                          "final_value_v": 0.45, "power_w": pytest.approx(9e-5)}
    assert tt.extra == {"process": "tt", "temp": "27", "v_VDD": "0.9"}
    assert ss.failed == ["dc_gain_db"]
    assert not ff.ok
    assert any("did not complete" in p for p in table.problems)
    assert table.supplies == {"i_VS_VDD": "v_VDD"}


def test_power_uses_each_rows_own_supply() -> None:
    tt, ss, _ = parse_table(TABLE).rows
    assert tt.metrics["power_w"] == pytest.approx(1e-4 * 0.9)
    assert ss.metrics["power_w"] == pytest.approx(1e-4 * 0.81)


def test_an_unsettled_value_is_withheld() -> None:
    ss = parse_table(TABLE).rows[1]
    assert ss.metrics["final_value_v"] is None
    assert "still moving" in ss.unsettled["final_value_v"]


def test_a_span_with_no_stated_tolerance_is_still_judged() -> None:
    text = ("AGRES v=1 bench=a/b\n"
            "ROW run=n status=ok x__span=0.5 x=1.0\nAGEND rows=1\n")
    row = parse_table(text).rows[0]
    assert row.metrics["x"] is None and "x" in row.unsettled


def test_a_table_cut_short_says_so() -> None:
    table = parse_table("AGRES v=1 bench=a/b\nROW run=n status=ok x=1\n")
    assert not table.complete
    assert any("AGEND" in p for p in table.problems)
    short = parse_table("AGRES v=1 bench=a/b\nROW run=n status=ok x=1\nAGEND rows=2\n")
    assert any("2 rows" in p for p in short.problems)


@pytest.mark.parametrize("expr", [
    'system("rm -rf ~")', "sh( \"x\")", 'deleteFile("/tmp/x")',
    'ddDeleteObj(ddGetObj("lib"))', 'evalstring("x")', 'load("~/x.il")',
])
def test_a_custom_expression_may_only_measure(expr) -> None:
    with pytest.raises(OceanError, match="may not call"):
        build_measures([{"name": "x", "expr": expr}], AC)


def test_ordinary_calculator_expressions_pass_the_vetting() -> None:
    for expr in ('ymax(VT("/out"))', 'value(VT("/out") 1u) - 0.45',
                 'slewRate(VT("/out") 0.1 nil 0.9 nil 10 90)', 'average(IT("/V0/PLUS"))'):
        (m,) = build_measures([{"name": "m", "expr": expr}], AC)
        assert m.expr == expr
