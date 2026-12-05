"""PVT corners and Monte Carlo: the grid, the scripts, and what is concluded."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest
from bifrost_mcp.corners import (
    summarise_corners,
    summarise_monte_carlo,
    yield_lower_bound,
)
from bifrost_mcp.ocean import (
    OceanError,
    build_measures,
    expand_pvt,
    parse_table,
    render_monte_carlo,
    render_script,
)
from bifrost_mcp.skillcheck import check

AC = {"ac": {"start": 1, "stop": 1e10, "dec": 20}}
PROCS = {"tt": [["/pdk/models.scs", "tt"]], "ss": [["/pdk/models.scs", "ss"]]}


# ------------------------------------------------------------------ the grid
def test_every_combination_is_one_run() -> None:
    runs = expand_pvt(processes=PROCS, temps=[-40, 27, 125],
                      variables={"v_VDD": 0.9}, supply_tolerance=0.1)
    assert len(runs) == 2 * 3 * 3
    labels = [r.label for r in runs]
    assert labels[0] == "tt_m40C_vlo" and "ss_125C_vhi" in labels
    assert len(set(labels)) == len(labels)
    low = runs[0]
    assert low.desvars["v_VDD"] == pytest.approx(0.81)
    assert low.model_files == [("/pdk/models.scs", "tt")]
    assert low.tag_text() == "process=tt temp=-40 v_VDD=0.81"


def test_explicit_supply_values_combine() -> None:
    runs = expand_pvt(processes={"tt": PROCS["tt"]}, temps=[27],
                      variables={"v_VDD": 0.9, "v_VDDH": 1.8},
                      supply_values={"v_VDD": [0.85, 0.95], "v_VDDH": [1.7, 1.9]})
    assert len(runs) == 4
    assert {(r.desvars["v_VDD"], r.desvars["v_VDDH"]) for r in runs} == {
        (0.85, 1.7), (0.85, 1.9), (0.95, 1.7), (0.95, 1.9)}


def test_without_a_supply_option_the_supply_stays_nominal() -> None:
    runs = expand_pvt(processes=PROCS, temps=[27], variables={"v_VDD": 0.9})
    assert [r.desvars for r in runs] == [{"v_VDD": 0.9}, {"v_VDD": 0.9}]


@pytest.mark.parametrize("kwargs, message", [
    ({"processes": {}}, "process corners"),
    ({"temps": []}, "temperatures"),
    ({"processes": {"t t": PROCS["tt"]}}, "plain name"),
    ({"processes": {"tt": ["/pdk/models.scs"]}}, "[[path, section]"),
    ({"supply_tolerance": 0.6}, "fraction"),
    ({"supply_tolerance": 0.1, "supply_values": {"v_VDD": [1.0]}}, "not both"),
    ({"supply_values": {"v_NOPE": [1.0]}}, "no such supply variable"),
    ({"temps": list(range(60)), "supply_tolerance": 0.1}, "max_runs"),
])
def test_a_bad_grid_is_refused(kwargs, message) -> None:
    args = {"processes": PROCS, "temps": [27], "variables": {"v_VDD": 0.9}}
    args.update(kwargs)
    with pytest.raises(OceanError, match=message.replace("[", r"\[")):
        expand_pvt(**args)


def test_the_pvt_script_passes_the_skill_checks() -> None:
    runs = expand_pvt(processes=PROCS, temps=[-40, 125],
                      variables={"v_VDD": 0.9}, supply_tolerance=0.1)
    text = render_script(
        lib="agent_scratch", cell="ota_tb", runs=runs, analyses=AC,
        measures=build_measures([{"metric": "dc_gain_db", "net": "out"}], AC),
        results_dir="~/.bifrost/sim/ota_tb/pvt", table_path="~/.bifrost/sim/ota_tb/pvt.txt")
    report = check(text)
    assert report.ok, report.render()
    assert text.count("agRun( agPort") == 12
    assert 'modelFile( list("/pdk/models.scs" "ss") )' in text


# --------------------------------------------------------- Monte Carlo script
def mc(**overrides) -> str:
    args = {"lib": "agent_scratch", "cell": "ota_tb", "analyses": AC,
            "measures": build_measures([{"metric": "dc_gain_db", "net": "out"},
                                        {"metric": "ugbw_hz", "net": "out"}], AC),
            "iterations": 200, "variation": "mismatch",
            "results_dir": "~/.bifrost/sim/ota_tb/mc",
            "table_path": "~/.bifrost/sim/ota_tb/mc.txt",
            "model_files": [("/pdk/models.scs", "mc")], "temp": 27,
            "desvars": {"v_VDD": 0.9}}
    args.update(overrides)
    return render_monte_carlo(**args)


def test_the_monte_carlo_script_passes_the_skill_checks() -> None:
    report = check(mc())
    assert report.ok, report.render()


def test_the_monte_carlo_script_runs_once_and_writes_a_row_per_iteration() -> None:
    text = mc()
    assert "?numIters 200" in text and "?analysisVariation 'mismatch" in text
    assert "monteRun()" in text and "agRun( agPort" not in text
    assert "kind=mc variation=mismatch iterations=200" in text
    assert "iterVsValue(name)" in text
    assert "agMonteRows(agPort 1 200" in text and "?startIter 1 " in text
    assert 'desVar( "v_VDD" 0.9 )' in text


@pytest.mark.parametrize("overrides, message", [
    ({"variation": "everything"}, "variation"),
    ({"iterations": 1}, "iterations"),
    ({"measures": build_measures([{"metric": "final_value_v", "net": "out"}],
                                 {"tran": {"stop": 1e-6}}),
      "analyses": {"tran": {"stop": 1e-6}}}, "settling"),
])
def test_a_bad_monte_carlo_request_is_refused(overrides, message) -> None:
    with pytest.raises(OceanError, match=message):
        mc(**overrides)


# ------------------------------------------------------------- PVT summary
CORNERS = """\
AGRES v=1 bench=agent_scratch/ota_tb supplies=i_VS_VDD:v_VDD tags=process,temp,v_VDD
ROW run=tt_27C_vnom process=tt temp=27 v_VDD=0.9 status=ok dc_gain_db=52 i_VS_VDD=1e-4
ROW run=ss_125C_vlo process=ss temp=125 v_VDD=0.81 status=ok dc_gain_db=47.5 i_VS_VDD=0.9e-4
ROW run=ff_m40C_vhi process=ff temp=-40 v_VDD=0.99 status=ok dc_gain_db=55 i_VS_VDD=1.3e-4
AGEND rows=3
"""
SPEC = {"dc_gain_db": {"min": 50}, "power_w": {"max": 1.2e-4}}


def test_the_worst_corner_is_named_with_its_margin() -> None:
    out = summarise_corners(parse_table(CORNERS), SPEC)
    gain = out["metrics"]["dc_gain_db"]
    assert gain["status"] == "fail" and gain["worst_run"] == "ss_125C_vlo"
    assert gain["margin"] == pytest.approx(-2.5)
    assert gain["worst_corner"] == {"process": "ss", "temp": "125", "v_VDD": "0.81"}
    power = out["metrics"]["power_w"]
    assert power["worst_run"] == "ff_m40C_vhi"
    assert power["worst"] == pytest.approx(1.3e-4 * 0.99)
    assert power["failing_runs"] == ["ff_m40C_vhi"]
    assert not out["pass"]
    assert out["headline"].startswith("2 of 3 corners fail")


def test_every_corner_passing_is_a_pass() -> None:
    out = summarise_corners(parse_table(CORNERS), {"dc_gain_db": {"min": 45}})
    assert out["pass"] and out["headline"] == "every spec met in all 3 corners"
    assert out["metrics"]["dc_gain_db"]["range"] == [47.5, 55]


def test_a_corner_that_did_not_run_is_never_a_pass() -> None:
    text = CORNERS.replace("AGEND rows=3", "ROW run=ff_125C_vhi status=error\nAGEND rows=4")
    out = summarise_corners(parse_table(text), {"dc_gain_db": {"min": 45}})
    assert not out["pass"]
    assert out["did_not_complete"] == ["ff_125C_vhi"]
    assert "not a pass" in out["headline"]


def test_a_table_cut_short_is_never_a_pass() -> None:
    text = CORNERS.replace("AGEND rows=3\n", "")
    out = summarise_corners(parse_table(text), {"dc_gain_db": {"min": 45}})
    assert not out["pass"] and out["problems"]


def test_a_measure_missing_in_one_corner_is_incomplete() -> None:
    text = CORNERS.replace("dc_gain_db=55", "dc_gain_db=nan")
    out = summarise_corners(parse_table(text), {"dc_gain_db": {"min": 45}})
    gain = out["metrics"]["dc_gain_db"]
    assert gain["status"] == "incomplete" and gain["missing_runs"] == ["ff_m40C_vhi"]
    assert not out["pass"]


@pytest.mark.parametrize("spec", [{"g": {}}, {"g": 50}, {"g": {"min": "50"}}])
def test_a_spec_without_a_numeric_limit_is_refused(spec) -> None:
    with pytest.raises(ValueError):
        summarise_corners(parse_table(CORNERS), spec)


# ------------------------------------------------------------- the yield bound
def test_all_passing_gives_the_rule_of_three_bound() -> None:
    assert yield_lower_bound(200, 200, 0.95) == pytest.approx(0.05 ** (1 / 200))
    assert yield_lower_bound(200, 200, 0.95) == pytest.approx(0.98513, abs=1e-4)


def test_the_bound_matches_the_exact_binomial_tail() -> None:
    bound = yield_lower_bound(95, 100, 0.95)
    tail = sum(math.comb(100, i) * bound ** i * (1 - bound) ** (100 - i)
               for i in range(95, 101))
    assert tail == pytest.approx(0.05, abs=1e-6)
    assert 0.89 < bound < 0.95


@pytest.mark.parametrize("passed, total", [(0, 10), (0, 0)])
def test_no_passes_bounds_at_zero(passed, total) -> None:
    assert yield_lower_bound(passed, total) == 0.0


def test_the_confidence_must_be_a_probability() -> None:
    with pytest.raises(ValueError):
        yield_lower_bound(5, 10, 1.5)


# ------------------------------------------------------------ MC summary
def mc_table(values: list[float | None], errors: int = 0) -> str:
    rows = [f"ROW run=mc{i + 1} status={'ok' if v is not None else 'error'} "
            f"iteration={i + 1} temp=27 dc_gain_db={'nan' if v is None else v}"
            for i, v in enumerate(values)]
    rows += [f"ROW run=mc{len(values) + j + 1} status=error iteration="
             f"{len(values) + j + 1} temp=27 dc_gain_db=nan" for j in range(errors)]
    return ("AGRES v=1 bench=agent_scratch/ota_tb tags=temp kind=mc "
            f"variation=mismatch iterations={len(rows)}\n"
            + "\n".join(rows) + f"\nAGEND rows={len(rows)}\n")


def test_the_distribution_and_sigma_to_the_limit() -> None:
    values = [50 + 0.1 * (i % 21 - 10) for i in range(100)]
    table = parse_table(mc_table(values))
    assert table.kind == "mc" and table.meta["variation"] == "mismatch"
    out = summarise_monte_carlo(table, {"dc_gain_db": {"min": 48.5}})
    gain = out["metrics"]["dc_gain_db"]
    mean = sum(values) / 100
    std = math.sqrt(sum((v - mean) ** 2 for v in values) / 99)
    assert gain["mean"] == pytest.approx(mean) and gain["std"] == pytest.approx(std)
    assert gain["sigma_to_limit"] == pytest.approx((mean - 48.5) / std)
    assert gain["fail"] == 0 and gain["yield"] == 1.0
    assert gain["yield_lower_bound"] == pytest.approx(0.05 ** (1 / 100))
    assert out["joint"]["pass"] == 100
    assert "at least 97.0% at 95% confidence" in out["headline"]


def test_failures_count_against_the_yield() -> None:
    values = [50.0] * 95 + [48.0] * 5
    out = summarise_monte_carlo(parse_table(mc_table(values)),
                                {"dc_gain_db": {"min": 49}})
    assert out["joint"]["yield"] == pytest.approx(0.95)
    assert out["joint"]["yield_lower_bound"] < 0.95


def test_iterations_that_produced_nothing_are_called_out() -> None:
    out = summarise_monte_carlo(parse_table(mc_table([50.0] * 40, errors=3)),
                                {"dc_gain_db": {"min": 49}})
    assert out["failed_iterations"] == 3 and out["usable"] == 40
    assert any("optimistic" in w for w in out["warnings"])


def test_a_small_sample_is_flagged() -> None:
    out = summarise_monte_carlo(parse_table(mc_table([50.0, 51.0, 49.5])), {})
    assert any("rough" in w for w in out["warnings"])
    assert out["joint"] is None
    assert out["metrics"]["dc_gain_db"]["n"] == 3


# ------------------------------------------------------------------ tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    uploads: dict[str, bytes] = {}

    def upload(data, path, **_):
        uploads[path] = data
        return {"verified": True, "bytes": len(data)}

    monkeypatch.setattr(srv.SESSION.terminal, "upload", upload)
    srv.uploads = uploads
    roles = {"VDD": {"supply": 0.9}, "VSS": {"ground": True},
             "inp": {"input": {"dc": 0.45, "ac": 0.5}},
             "inn": {"input": {"dc": 0.45, "ac": -0.5}},
             "out": {"output": True, "load_cap": 1e-12},
             "ibias": {"bias_current": 20e-6, "into_dut": True}}
    srv.plan_testbench("agent_scratch", "ota_5t", roles,
                       pins=["VDD", "VSS", "inp", "inn", "out", "ibias"])
    return srv


MEASURES = [{"metric": "dc_gain_db", "net": "out"}, {"metric": "power_w"}]
DC_AC = {"dc": {}, **AC}


def test_pvt_script_tool(server) -> None:
    out = json.loads(server.pvt_script(
        "ota_5t_tb_ideal", DC_AC, MEASURES, PROCS, [-40, 27, 125],
        supply_tolerance=0.1))
    assert len(out["corners"]) == 18
    script = server.uploads[out["script"]].decode()
    assert check(script).ok
    assert "supplies=i_VS_VDD:v_VDD" in script
    assert 'desVar( "v_VDD" 0.99 )' in script
    assert "summarise_corners" in out["next"]


def test_pvt_script_refuses_a_grid_too_large(server) -> None:
    out = server.pvt_script("ota_5t_tb_ideal", DC_AC, MEASURES, PROCS,
                            list(range(30)), supply_tolerance=0.1)
    assert out.startswith("[bad_input]") and "max_runs" in out
    assert server.uploads == {}


def test_monte_carlo_script_tool(server) -> None:
    out = json.loads(server.monte_carlo_script(
        "ota_5t_tb_ideal", DC_AC, MEASURES, iterations=100,
        model_files=[["/pdk/models.scs", "mc"]]))
    script = server.uploads[out["script"]].decode()
    assert check(script).ok
    assert "?numIters 100" in script and out["variation"] == "mismatch"


def test_the_summaries_read_the_table_exactly(server, monkeypatch) -> None:
    monkeypatch.setattr(server.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=CORNERS))
    out = json.loads(server.summarise_corners("~/.bifrost/sim/x/pvt.txt", SPEC))
    assert out["metrics"]["dc_gain_db"]["worst_run"] == "ss_125C_vlo"
    assert server.summarise_monte_carlo("x", SPEC).count("not written by a Monte") == 1
    assert server.summarise_corners("x", {"g": {}}).startswith("[bad_input]")

    monkeypatch.setattr(server.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=mc_table([50.0] * 40)))
    assert server.summarise_corners("x", SPEC).startswith("[bad_input]")
    out = json.loads(server.summarise_monte_carlo("x", {"dc_gain_db": {"min": 49}}))
    assert out["variation"] == "mismatch" and out["joint"]["pass"] == 40


def test_unknown_benches_are_not_found(server) -> None:
    assert server.pvt_script("nope", AC, MEASURES, PROCS, [27]).startswith("[not_found]")
    assert server.monte_carlo_script("nope", AC, MEASURES).startswith("[not_found]")
