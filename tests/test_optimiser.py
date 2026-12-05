"""The optimiser: scoring, the pattern search, its fences, and the tools.

The "circuit" is an invented smooth function of two design variables, so the
search can be run to the end here: gain rises with width and length, power
with width.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest
from bifrost_mcp import optimiser
from bifrost_mcp.ocean import parse_table
from bifrost_mcp.skillcheck import check

VARS = {"w_in": {"min": 1e-6, "max": 16e-6, "start": 2e-6},
        "l_in": {"min": 1e-7, "max": 1e-6, "start": 1e-7}}
SPEC = {"gain_db": {"min": 50}, "ugbw_hz": {"min": 50e6}}
POWER = {"metric": "power_w", "goal": "min"}


def plant(w: float, length: float) -> dict[str, float]:
    gain = 30 + 10 * math.log10(w / 1e-6) + 12 * math.log10(length / 1e-7)
    ugbw = 300e6 * (w / 1e-6) ** 0.5 * (1e-7 / length)
    return {"gain_db": gain, "ugbw_hz": ugbw, "power_w": 5e-5 * w / 1e-6}


def table_for(cands, *, fail=(), drop=()) -> str:
    lines = ["AGRES v=1 bench=agent_scratch/ota_tb_ideal tags=w_in,l_in"]
    for c in cands:
        tags = f"w_in={c.values['w_in']:.6g} l_in={c.values['l_in']:.6g}"
        if c.label in fail:
            lines.append(f"ROW run={c.label} {tags} status=error")
            continue
        m = plant(c.values["w_in"], c.values["l_in"])
        body = " ".join(f"{k}={v:.6g}" for k, v in m.items() if k not in drop)
        lines.append(f"ROW run={c.label} {tags} status=ok {body}")
    lines.append(f"AGEND rows={len(cands)}")
    return "\n".join(lines) + "\n"


def run_to_the_end(opt, **kw) -> optimiser.Optimisation:
    for _ in range(60):
        cands = opt.next_round()
        if not cands:
            break
        opt.take(parse_table(table_for(cands, **kw)))
        if opt.done:
            break
    return opt


def new(spec=SPEC, objective=POWER, variables=VARS, **kw):
    return optimiser.Optimisation(
        name="t", bench="ota_tb_ideal", variables=optimiser.make_variables(variables),
        spec=spec, objective=objective, **kw)


# --------------------------------------------------------------- the pieces
@pytest.mark.parametrize("variables, message", [
    ({}, "give the design"),
    ({"w": {"min": 1, "max": 2}}, "start"),
    ({"w": {"min": 2, "max": 1, "start": 1.5}}, "below max"),
    ({"w": {"min": 1, "max": 2, "start": 3}}, "within"),
    ({"w": {"min": 0, "max": 2, "start": 1}}, "positive"),
    ({"w x": {"min": 1, "max": 2, "start": 1}}, "name"),
    ({f"v{i}": {"min": 1, "max": 2, "start": 1} for i in range(7)}, "at most 6"),
])
def test_bounds_are_the_designers_and_must_make_sense(variables, message) -> None:
    with pytest.raises(optimiser.OptimiseError, match=message):
        optimiser.make_variables(variables)


def test_violation_is_normalised_by_each_limit() -> None:
    s = optimiser.score({"gain_db": 45, "ugbw_hz": 40e6}, SPEC, None)
    assert s[0] == pytest.approx(0.1 + 0.2)
    feasible = optimiser.score({"gain_db": 55, "ugbw_hz": 60e6}, SPEC, None)
    assert feasible[0] == 0 and feasible[1] == pytest.approx(-0.1)  # min margin 10 %
    assert feasible[2] == feasible[1]
    assert optimiser.score({"gain_db": 55}, SPEC, None) is None
    assert optimiser.score({"gain_db": 55, "ugbw_hz": 6e7}, SPEC, POWER) is None


def test_less_violation_wins_before_any_objective() -> None:
    assert optimiser.better((0.0, 5.0, 0.0), (0.01, -100.0, -1.0))
    assert optimiser.better((0.0, 1.0, 0.0), (0.0, 2.0, -1.0))
    # the same objective: the larger margin wins
    assert optimiser.better((0.0, 1.0, -0.3), (0.0, 1.0, -0.1))
    assert not optimiser.better((0.0, 1.0, -0.1), (0.0, 1.0, -0.1))
    assert not optimiser.better(None, (1.0, 1.0, 1.0))
    assert optimiser.better((9.0, 9.0, 9.0), None)


def test_the_first_round_is_the_start_and_its_neighbours() -> None:
    opt = new()
    cands = opt.next_round()
    assert cands[0].label == "o1_start" and cands[0].values == {"w_in": 2e-6, "l_in": 1e-7}
    # l_in starts on its lower bound, so only one of its two neighbours exists
    assert len(cands) == 1 + 3
    for c in cands:
        assert 1e-6 <= c.values["w_in"] <= 16e-6 and 1e-7 <= c.values["l_in"] <= 1e-6


# ------------------------------------------------------------------ the loop
def test_it_finds_the_least_power_that_meets_the_spec() -> None:
    opt = run_to_the_end(new())
    result = opt.result()
    assert result["done"] and "converged" in result["reason"]
    assert result["meets_spec"] is True and opt.start.score[0] > 0
    best = plant(opt.best.values["w_in"], opt.best.values["l_in"])
    assert best["gain_db"] >= 50 - 1e-6 and best["ugbw_hz"] >= 50e6 * (1 - 1e-6)
    # By hand: longest L (the bound), then gain = 50 dB sets W = 10^0.8 um.
    optimum = 5e-5 * 10 ** 0.8
    assert optimum <= best["power_w"] <= 1.05 * optimum
    assert result["at_bound"] == ["l_in"]


def test_it_is_deterministic() -> None:
    a, b = run_to_the_end(new()), run_to_the_end(new())
    assert a.best.values == b.best.values and a.round == b.round


def test_centring_without_an_objective_lands_inside_the_spec() -> None:
    opt = run_to_the_end(new(objective=None))
    assert opt.result()["meets_spec"] is True
    assert opt.best.score[1] < 0                  # every margin is positive


def test_a_point_on_a_bound_is_flagged() -> None:
    narrow = {"w_in": {"min": 1e-6, "max": 3e-6, "start": 2e-6},
              "l_in": {"min": 1e-7, "max": 2e-7, "start": 1e-7}}
    result = run_to_the_end(new(variables=narrow, objective=None)).result()
    assert result["at_bound"] and "bound" in result["at_bound_note"]


def test_a_failed_run_is_never_the_best() -> None:
    opt = new()
    cands = opt.next_round()
    winner = cands[1].label
    opt.take(parse_table(table_for(cands, fail=(winner,))))
    assert opt.best.label != winner
    assert next(c for c in opt.history[0]["candidates"]
                if c["label"] == winner)["status"] == "failed"


def test_a_start_without_every_number_stops_it() -> None:
    opt = new()
    opt.take(parse_table(table_for(opt.next_round(), drop=("ugbw_hz",))))
    assert opt.done and "starting point" in opt.reason


def test_results_without_a_round_are_refused() -> None:
    with pytest.raises(optimiser.OptimiseError, match="no round"):
        new().take(parse_table(table_for([])))


# -------------------------------------------------------------------- tools
ROLES = {
    "VDD": {"supply": 0.9}, "VSS": {"ground": True},
    "inp": {"input": {"dc": 0.45, "ac": 0.5}},
    "inn": {"input": {"dc": 0.45, "ac": -0.5}},
    "out": {"output": True, "load_cap": 1e-12},
    "ibias": {"bias_current": 20e-6, "into_dut": True},
}
AC = {"ac": {"start": 1, "stop": 1e10, "dec": 20}}
MEASURES = [{"metric": "dc_gain_db", "net": "out"}, {"metric": "ugbw_hz", "net": "out"}]
TOOL_SPEC = {"dc_gain_db": {"min": 50}, "ugbw_hz": {"min": 50e6}}


@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp import tiers
    from bifrost_mcp.journal import Journal

    journal = Journal(tmp_path / "j.jsonl")
    monkeypatch.setattr(srv.SESSION, "journal", journal)
    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "optimisations", {})
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: uploads.update({path: data})
                        or {"verified": True})

    def read(path):
        cands = srv.SESSION.optimisations["opt1"]["opt"].pending
        text = table_for([SimpleNamespace(label=c.label, values=c.values)
                          for c in cands])
        return SimpleNamespace(text=text.replace("gain_db=", "dc_gain_db="))

    monkeypatch.setattr(srv.SESSION.pixel, "read_file", read)
    srv.plan_testbench("agent_scratch", "ota", ROLES,
                       pins=["VDD", "VSS", "inp", "inn", "out", "ibias"])
    srv.uploads = uploads
    srv.clear = lambda: [tiers.record(journal, tiers.make_result(
        "agent_scratch/ota", tier, check, "pass")) for tier, check in (
        ("checks", "review"), ("operating_point", "operating_point"),
        ("block_alone", "nominal"))]
    return srv


def start(server, **kw):
    args = {"name": "opt1", "bench_cell": "ota_tb_ideal", "analyses": AC,
            "measures": MEASURES, "variables": VARS, "spec": TOOL_SPEC,
            "block": "agent_scratch/ota"}
    args.update(kw)
    return server.optimise_start(**args)


def test_it_refuses_a_block_that_is_not_verified(server) -> None:
    out = start(server)
    assert out.startswith("[refused]") and "block-alone" in out


def test_start_step_and_status(server) -> None:
    server.clear()
    out = json.loads(start(server))
    text = server.uploads[out["script"]].decode()
    assert check(text).ok and 'desVar( "w_in" 2u )' in text
    assert out["round"] == 1 and "o1_start" in out["candidates"]
    step = json.loads(server.optimise_step("opt1"))
    assert step["round"] == 2 and "best_so_far" in step
    status = json.loads(server.optimise_status("opt1"))
    assert status["rounds"] == 2 and len(status["history"]) == 1
    for _ in range(40):
        step = json.loads(server.optimise_step("opt1"))
        if step.get("done"):
            break
    assert step["done"] and step["meets_spec"] and "proposal" in step["next"]


def test_bad_requests(server) -> None:
    server.clear()
    assert start(server, spec={"psrr_db": {"min": 60}}).startswith("[bad_input] not measured")
    assert start(server, variables={"v_VDD": {"min": 0.8, "max": 1, "start": 0.9}}
                 ).startswith("[bad_input] v_VDD already belong")
    assert start(server, objective={"metric": "power_w", "goal": "up"}).startswith(
        "[bad_input]")
    assert server.optimise_step("nope").startswith("[not_found]")
