"""The learning tools: what is learned from tables read, and the jobs that use it.

The bench is planned as in the optimiser's tests; the "simulator" is the
same invented smooth plant, and for high-sigma a plane in the variation
variables, so every answer is known.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from test_optimiser import AC, MEASURES, ROLES, VARS, plant

SPEC = {"dc_gain_db": {"min": 50}, "ugbw_hz": {"min": 50e6}}
HEADER = "AGRES v=1 bench=agent_scratch/ota_tb_ideal tags={tags}"


def table(cands, tags=("w_in", "l_in"), metrics=None, kind="") -> str:
    lines = [HEADER.format(tags=",".join(tags)) + (f" kind={kind}" if kind else "")]
    for c in cands:
        m = (metrics or (lambda v: {("dc_gain_db" if k == "gain_db" else k): x
                                    for k, x in plant(v["w_in"], v["l_in"]).items()}))(c.values)
        tag = " ".join(f"{k}={c.values[k]:.9g}" for k in tags)
        body = " ".join(f"{k}={v:.9g}" for k, v in m.items())
        lines.append(f"ROW run={c.label} {tag} status=ok {body}")
    lines.append(f"AGEND rows={len(cands)}")
    return "\n".join(lines) + "\n"


def sweep(n=12, mult=5):
    """w and l both log-spaced; mult coprime with n puts l at n values."""
    out = []
    for i in range(n):
        w = 1e-6 * 16 ** (i / (n - 1))
        length = 1e-7 * 10 ** ((i * mult % n) / (n - 1))
        out.append(SimpleNamespace(label=f"s{i}", values={"w_in": w, "l_in": length}))
    return out


@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp import tiers
    from bifrost_mcp.journal import Journal

    journal = Journal(tmp_path / "j.jsonl")
    for attr, value in (("journal", journal), ("benches", {}), ("surrogates", {}),
                        ("bayes", {}), ("high_sigma", {}), ("optimisations", {})):
        monkeypatch.setattr(srv.SESSION, attr, value)
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: {"verified": True})
    files: dict[str, str] = {}

    def read(path):
        if path in files:
            return SimpleNamespace(text=files[path])
        for job in srv.SESSION.bayes.values():
            if job["job"].pending:
                return SimpleNamespace(text=table(job["job"].pending))
        for job in srv.SESSION.high_sigma.values():
            hs = job["job"]
            if hs.pending:
                names = [v.name for v in hs.variations]
                return SimpleNamespace(text=table(
                    hs.pending, tags=names,
                    metrics=lambda v: {"dc_gain_db": 60 - 2 * (v["dvos"] / 1e-3),
                                       "ugbw_hz": 1e8}))
        raise FileNotFoundError(path)

    monkeypatch.setattr(srv.SESSION.pixel, "read_file", read)
    srv.plan_testbench("agent_scratch", "ota", ROLES,
                       pins=["VDD", "VSS", "inp", "inn", "out", "ibias"])
    srv.files = files
    srv.clear = lambda: [tiers.record(journal, tiers.make_result(
        "agent_scratch/ota", tier, check, "pass")) for tier, check in (
        ("checks", "review"), ("operating_point", "operating_point"),
        ("block_alone", "nominal"))]
    return srv


# ------------------------------------------------------------- the surrogate
def test_a_table_read_is_learned_and_the_model_is_graded(server) -> None:
    server.files["/sim/sweep.txt"] = table(sweep(14))
    server.read_sim_table("/sim/sweep.txt")
    fit = json.loads(server.surrogate_fit("ota_tb_ideal"))
    assert fit["bench"] == "agent_scratch/ota_tb_ideal" and fit["rows"] == 14
    assert {i["name"] for i in fit["inputs"]} == {"w_in", "l_in"}
    assert fit["quality"]["dc_gain_db"]["loo_r2"] > 0.95
    # Gain is 10 log10(w) + 12 log10(l): l matters a little more per decade.
    assert "w_in" in fit["length_scales"]["dc_gain_db"]


def test_a_prediction_has_a_band_and_is_labelled_as_one(server) -> None:
    server.files["/sim/sweep.txt"] = table(sweep(14))
    server.read_sim_table("/sim/sweep.txt")
    out = json.loads(server.surrogate_predict(
        "agent_scratch/ota_tb_ideal", [{"w_in": 4e-6, "l_in": 3e-7},
                                       {"w_in": 64e-6, "l_in": 3e-7}], ["dc_gain_db"]))
    assert out["kind"] == "prediction"
    inside, outside = out["predictions"]
    truth = plant(4e-6, 3e-7)["gain_db"]
    lo, hi = inside["metrics"]["dc_gain_db"]["band_95"]
    assert lo <= truth <= hi and "extrapolating" not in inside
    assert "w_in is outside the range simulated" in outside["extrapolating"]


def test_an_input_seen_at_two_values_is_flagged_between_them(server) -> None:
    """Leave-one-out cannot catch this: every run has a twin at its l."""
    server.files["/sim/two.txt"] = table(sweep(14, mult=7))    # l at two values
    server.read_sim_table("/sim/two.txt")
    fit = json.loads(server.surrogate_fit("ota_tb_ideal"))
    assert any(w.startswith("l_in: only 2 values") for w in fit["warnings"])
    [pred] = json.loads(server.surrogate_predict(
        "ota_tb_ideal", [{"w_in": 4e-6, "l_in": 3e-7}]))["predictions"]
    assert "l_in lies between the only 2 values simulated" in pred["extrapolating"]


def test_what_was_learned_survives_a_restart(server) -> None:
    server.files["/sim/sweep.txt"] = table(sweep(10))
    server.summarise_corners("/sim/sweep.txt", SPEC)
    server.read_sim_table("/sim/sweep.txt")              # a re-read is not a duplicate
    server.SESSION.surrogates.clear()
    assert json.loads(server.surrogate_fit("ota_tb_ideal"))["rows"] == 10


def test_monte_carlo_tables_teach_nothing(server) -> None:
    server.files["/sim/mc.txt"] = table(sweep(10), kind="mc")
    out = server.surrogate_learn("/sim/mc.txt")
    assert out.startswith("[bad_input]") and "does not" in out
    assert server.surrogate_fit("ota_tb_ideal").startswith("[not_ready]")


def test_surrogate_learn_adds_a_table_not_read_otherwise(server) -> None:
    server.files["/old/run.txt"] = table(sweep(8))
    out = json.loads(server.surrogate_learn("/old/run.txt"))
    assert out == {"bench": "agent_scratch/ota_tb_ideal", "learned": 8, "rows_now": 8}


# --------------------------------------------------------- Bayesian sizing
def bo(server, **kw):
    args = {"name": "b1", "bench_cell": "ota_tb_ideal", "analyses": AC,
            "measures": MEASURES, "variables": VARS, "spec": SPEC,
            "block": "agent_scratch/ota", "objective": None, "max_sims": 30}
    args.update(kw)
    return server.bo_start(**args)


def test_bayesian_sizing_is_fenced_like_the_optimiser(server) -> None:
    out = bo(server)
    assert out.startswith("[refused]") and "block-alone" in out


def test_bayesian_sizing_runs_to_a_simulated_proposal(server) -> None:
    server.clear()
    first = json.loads(bo(server))
    assert first["round"] == 1 and "b1_start" in first["candidates"]
    assert "bo_step('b1')" in first["next"]
    for _ in range(30):
        step = json.loads(server.bo_step("b1"))
        if step.get("done"):
            break
    assert step["done"] and step["meets_spec"] and "proposal" in step["next"]
    assert step["simulations"] <= 30
    best = step["best"]
    assert best["metrics"]["dc_gain_db"] == pytest.approx(
        plant(best["values"]["w_in"], best["values"]["l_in"])["gain_db"], rel=1e-6)
    status = json.loads(server.bo_status("b1"))
    assert status["history"][0]["why"] == "start and a Latin hypercube"
    # Its runs became training data.
    assert json.loads(server.surrogate_fit("ota_tb_ideal"))["rows"] == step["simulations"]


def test_bayesian_sizing_bad_requests(server) -> None:
    server.clear()
    assert bo(server, spec={"psrr_db": {"min": 60}}).startswith("[bad_input] not measured")
    assert bo(server, objective={"metric": "power_w", "goal": "up"}).startswith("[bad_input]")
    assert bo(server, name="two words").startswith("[bad_input]")
    assert server.bo_step("nope").startswith("[not_found]")


# ---------------------------------------------------------------- high sigma
def hs(server, **kw):
    args = {"name": "h1", "bench_cell": "ota_tb_ideal", "analyses": AC,
            "measures": MEASURES, "spec": SPEC, "block": "agent_scratch/ota",
            "variations": {"dvos": {"nominal": 0.0, "sigma": 1e-3},
                           "dbeta": {"nominal": 1.0, "sigma": 0.01}},
            "max_sims": 3000}
    args.update(kw)
    return server.high_sigma_start(**args)


def test_high_sigma_is_fenced(server) -> None:
    assert hs(server).startswith("[refused]")


def test_high_sigma_runs_to_an_estimate_with_an_interval(server) -> None:
    """Gain = 60 - 2 xi: below 50 dB beyond xi = 5, so P = Phi(-5)."""
    server.clear()
    first = json.loads(hs(server))
    assert first["stage"] == "explore" and "high_sigma_step('h1')" in first["next"]
    for _ in range(40):
        step = json.loads(server.high_sigma_step("h1"))
        if step.get("done"):
            break
    truth = 0.5 * math.erfc(5 / math.sqrt(2))
    assert step["kind"] == "estimate" and step["done"]
    lo, hi = step["ci95"]
    assert lo <= truth <= hi
    assert step["failure_probability"] == pytest.approx(truth, rel=0.15)
    assert "not a bound" in step["next"] and step["assumptions"]
    assert json.loads(server.high_sigma_status("h1"))["history"]
    # High-sigma rounds are not training data for the design model.
    assert server.surrogate_fit("ota_tb_ideal").startswith("[not_ready]")


def test_high_sigma_bad_requests(server) -> None:
    server.clear()
    assert hs(server, variations={"dvos": {"nominal": 0, "sigma": -1}}).startswith(
        "[bad_input] dvos: sigma must be positive")
    assert hs(server, variations={"v_VDD": {"nominal": 0.9, "sigma": 0.01}}).startswith(
        "[bad_input] v_VDD already belong")
    assert server.high_sigma_step("nope").startswith("[not_found]")
