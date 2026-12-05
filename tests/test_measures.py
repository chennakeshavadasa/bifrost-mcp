"""Transient, distortion and noise measures, and PSRR/CMRR from one bench."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest
from bifrost_mcp import rejection
from bifrost_mcp.ocean import (
    OceanError,
    Run,
    build_measures,
    parse_table,
    render_script,
)
from bifrost_mcp.skillcheck import check
from bifrost_mcp.testbench import plan

TRAN = {"tran": {"stop": 2e-6}}
NOISE = {"noise": {"start": 1, "stop": 1e9, "dec": 10, "p": "/out", "n": "/gnd!"},
         "ac": {"start": 1, "stop": 1e9, "dec": 10}}
PINS = ["VDD", "VSS", "inp", "inn", "out", "ibias"]
ROLES = {
    "VDD": {"supply": 0.9}, "VSS": {"ground": True},
    "inp": {"input": {"dc": 0.45, "ac": 0.5}},
    "inn": {"input": {"dc": 0.45, "ac": -0.5}},
    "out": {"output": True, "load_cap": 1e-12},
    "ibias": {"bias_current": 20e-6, "into_dut": True},
}


def one(request, analyses=TRAN, **kw):
    return build_measures([request], analyses, **kw)[0]


# ------------------------------------------------------------ transient
def test_slew_rate_between_levels_of_the_step() -> None:
    m = one({"metric": "slew_rate_v_per_s", "net": "out", "window": [1e-6, 2e-6]})
    assert m.expr == 'abs(slewRate(VT("/out") 1u t 2u t 10 90))'
    m = one({"metric": "slew_rate_v_per_s", "net": "out", "window": [1e-6, 2e-6],
             "levels": [20, 80]})
    assert "20 80" in m.expr


def test_settling_needs_the_band_from_the_spec() -> None:
    with pytest.raises(OceanError, match="percent"):
        one({"metric": "settling_time_s", "net": "out", "window": [1e-6, 2e-6]})
    m = one({"metric": "settling_time_s", "net": "out", "window": [1e-6, 2e-6],
             "percent": 0.1})
    assert m.expr == 'settlingTime(VT("/out") 1u t 2u t 0.1)'


def test_overshoot_of_a_differential_output() -> None:
    m = one({"metric": "overshoot_pct", "net": "outp", "ref": "outn",
             "window": [0, 2e-6]})
    assert m.expr == 'overshoot((VT("/outp") - VT("/outn")) 0 t 2u t)'


@pytest.mark.parametrize("request_, message", [
    ({"metric": "slew_rate_v_per_s", "net": "out"}, "window"),
    ({"metric": "slew_rate_v_per_s", "net": "out", "window": [2e-6, 1e-6]}, "increasing"),
    ({"metric": "slew_rate_v_per_s", "net": "out", "window": [0, 3e-6]}, "after the transient"),
    ({"metric": "slew_rate_v_per_s", "net": "out", "window": [0, 1e-6],
      "levels": [90, 10]}, "levels"),
])
def test_a_bad_window_is_refused(request_, message) -> None:
    with pytest.raises(OceanError, match=message):
        one(request_)


def test_thd_needs_a_coherent_window() -> None:
    ok = one({"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6],
              "fundamental": 10e6})
    assert ok.expr == 'thd(VT("/out") 1u 2u 4096 1e+07)'
    with pytest.raises(OceanError, match="whole number"):
        one({"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6],
             "fundamental": 10.5e6})
    with pytest.raises(OceanError, match="power of two"):
        one({"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6],
             "fundamental": 10e6, "points": 1000})
    with pytest.raises(OceanError, match="fundamental"):
        one({"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6]})


# ---------------------------------------------------------------- noise
def test_integrated_output_noise_over_a_band() -> None:
    m = one({"metric": "noise_out_vrms", "band": [1e3, 1e6]}, NOISE)
    assert m.expr == "sqrt(integ(VN2() 1000 1e+06))" and m.needs == "noise"


def test_input_referred_noise_divides_by_the_gain() -> None:
    m = one({"metric": "noise_in_v_per_rthz", "net": "out", "freq": 1e3}, NOISE,
            ac_drive=1.0)
    assert m.expr == '(value(VN() 1000) / value(mag(VF("/out")) 1000))'
    m = one({"metric": "noise_in_v_per_rthz", "net": "out", "freq": 1e3}, NOISE,
            ac_drive=0.5)
    assert 'mag(VF("/out") / 0.5)' in m.expr


def test_noise_needs_its_analyses() -> None:
    with pytest.raises(OceanError, match="noise analysis"):
        one({"metric": "noise_out_vrms", "band": [1, 10]}, TRAN)
    with pytest.raises(OceanError, match="ac analysis"):
        one({"metric": "noise_in_v_per_rthz", "net": "out", "freq": 1e3},
            {"noise": NOISE["noise"]})
    with pytest.raises(OceanError, match="freq"):
        one({"metric": "noise_in_v_per_rthz", "net": "out"}, NOISE)


def test_a_script_with_every_new_measure_passes_the_skill_checks() -> None:
    analyses = {**TRAN, **NOISE}
    measures = build_measures([
        {"metric": "slew_rate_v_per_s", "net": "out", "window": [1e-6, 2e-6]},
        {"metric": "settling_time_s", "net": "out", "window": [1e-6, 2e-6],
         "percent": 0.1},
        {"metric": "overshoot_pct", "net": "out", "window": [1e-6, 2e-6]},
        {"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6],
         "fundamental": 1e7},
        {"metric": "noise_out_vrms", "band": [1e3, 1e6]},
        {"metric": "noise_in_v_per_rthz", "net": "out", "freq": 1e3},
    ], analyses)
    text = render_script(lib="agent_scratch", cell="ota_tb", runs=[Run("nominal")],
                         analyses=analyses, measures=measures,
                         results_dir="~/.bifrost/sim/x", table_path="~/.bifrost/sim/x.txt")
    assert check(text).ok, check(text).render()
    assert "analysis( 'noise ?start 1 ?stop 1e+09 ?dec 10 ?p \"/out\" ?n \"/gnd!\" )" in text


# ------------------------------------------------------- PSRR and CMRR
def bench(roles=ROLES, pins=PINS):
    return plan(dut_lib="agent_scratch", dut_cell="ota_5t", pins=pins, roles=roles)


def test_one_bench_driven_three_ways() -> None:
    runs = rejection.rejection_runs(bench(), "rej")
    assert [r.label for r in runs] == ["rej_dm", "rej_cm", "rej_sup_VS_VDD"]
    dm, cm, sup = runs
    assert dm.fixed == {"ac_inp": 0.5, "ph_inp": 0.0, "ac_inn": 0.5, "ph_inn": 180.0,
                        "ac_VDD": 0.0}
    assert cm.fixed["ac_inp"] == cm.fixed["ac_inn"] == 1.0
    assert cm.fixed["ph_inn"] == 0.0 and cm.fixed["ac_VDD"] == 0.0
    assert sup.fixed["ac_inp"] == sup.fixed["ac_inn"] == 0.0 and sup.fixed["ac_VDD"] == 1.0
    assert dm.tags == {"mode": "dm", "drive": "1"}
    assert sup.desvars == {"v_VDD": 0.9}


def test_a_single_ended_bench_has_no_cmrr_run() -> None:
    roles = {**ROLES, "inn": {"bias_voltage": 0.45}}
    labels = [r.label for r in rejection.rejection_runs(bench(roles), "rej")]
    assert labels == ["rej_dm", "rej_sup_VS_VDD"]


def test_a_bench_with_no_ac_input_is_refused() -> None:
    roles = {**ROLES, "inp": {"input": {"dc": 0.45}}, "inn": {"input": {"dc": 0.45}}}
    with pytest.raises(OceanError, match="no AC input"):
        rejection.rejection_runs(bench(roles), "rej")


def test_the_rejection_script_sets_every_variable_and_passes_checks() -> None:
    runs = rejection.rejection_runs(bench(), "rej")
    text = render_script(lib="agent_scratch", cell="ota_5t_tb_ideal", runs=runs,
                         analyses={"ac": {"start": 1, "stop": 1e9, "dec": 10}},
                         measures=[rejection.gain_measure("out", None, 1.0)],
                         results_dir="~/.bifrost/sim/x", table_path="~/.bifrost/sim/x.txt")
    assert check(text).ok, check(text).render()
    assert text.count('desVar( "ac_VDD" 1 )') == 1
    assert text.count('desVar( "ac_VDD" 0 )') == 2
    assert 'agRun( agPort "rej_cm" "mode=cm drive=1 v_VDD=0.9" )' in text
    assert r'value(dB20(VF(\"/out\")) 1)' in text


TABLE = """\
AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal tags=mode,drive,v_VDD
ROW run=rej_dm mode=dm drive=1 v_VDD=0.9 status=ok gain_db_raw=52
ROW run=rej_cm mode=cm drive=1 v_VDD=0.9 status=ok gain_db_raw=-20
ROW run=rej_sup_VS_VDD mode=supply_VS_VDD drive=1 v_VDD=0.9 status=ok gain_db_raw=-8
AGEND rows=3
"""


def test_rejection_ratios_are_differences_in_db() -> None:
    out = rejection.summarise(parse_table(TABLE), {"cmrr_db": {"min": 70},
                                                   "psrr_db": {"min": 50}})
    assert out["cmrr_db"] == pytest.approx(72)
    assert out["psrr_db"] == {"VS_VDD": pytest.approx(60)}
    assert out["pass"] is True
    assert out["headline"] == "CMRR 72.0 dB, worst PSRR 60.0 dB (VS_VDD)"


def test_the_drive_is_divided_out() -> None:
    text = TABLE.replace("rej_dm mode=dm drive=1", "rej_dm mode=dm drive=0.5")
    out = rejection.summarise(parse_table(text))
    assert out["gains_db"]["dm"] == pytest.approx(52 - 20 * math.log10(0.5))


def test_a_run_that_failed_is_not_a_pass() -> None:
    text = TABLE.replace("mode=cm drive=1 v_VDD=0.9 status=ok gain_db_raw=-20",
                         "mode=cm drive=1 v_VDD=0.9 status=error")
    out = rejection.summarise(parse_table(text), {"cmrr_db": {"min": 70}})
    assert out["pass"] is False and out["missing"] == ["cmrr_db"]
    with pytest.raises(OceanError):
        rejection.summarise(parse_table(TABLE), {"gain": {"min": 1}})


@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: uploads.update({path: data}) or
                        {"verified": True})
    srv.uploads = uploads
    srv.plan_testbench("agent_scratch", "ota_5t", ROLES, pins=PINS)
    return srv


def test_rejection_tools(server, monkeypatch) -> None:
    out = json.loads(server.rejection_script(
        "ota_5t_tb_ideal", {"start": 10, "stop": 1e9, "dec": 10}, "out"))
    assert out["at_hz"] == 10 and set(out["runs"].values()) == {
        "dm", "cm", "supply_VS_VDD"}
    assert check(server.uploads[out["script"]].decode()).ok
    monkeypatch.setattr(server.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=TABLE))
    got = json.loads(server.summarise_rejection(
        "x", {"psrr_db": {"min": 65}}, block="lib/ota"))
    assert got["failed"] == ["psrr_db"] and got["recorded"]["status"] == "fail"
    assert server.rejection_script("nope", {}, "out").startswith("[not_found]")


def test_testbench_script_still_sets_the_ac_variables(server) -> None:
    out = json.loads(server.testbench_script(
        "ota_5t_tb_ideal", {"ac": {"start": 1, "stop": 1e9, "dec": 10}},
        [{"metric": "dc_gain_db", "net": "out"}]))
    text = server.uploads[out["script"]].decode()
    assert 'desVar( "ac_inp" 0.5 )' in text and 'desVar( "ph_inn" 180 )' in text
    assert '"nominal" "v_VDD=0.9"' in text
