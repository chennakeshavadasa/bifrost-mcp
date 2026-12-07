"""The verification ledger: verify up, in order, and integration vs the model."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from bifrost_mcp import tiers
from bifrost_mcp.audit import build as build_audit
from bifrost_mcp.journal import Journal


@pytest.fixture
def journal(tmp_path) -> Journal:
    return Journal(tmp_path / "j.jsonl")


def put(journal, block, tier, check, status, **kw) -> None:
    tiers.record(journal, tiers.make_result(block, tier, check, status, **kw))


def status(journal, block="lib/ota") -> dict:
    return tiers.block_status(tiers.results_from_journal(journal), block)


# ------------------------------------------------------------------ ledger
def test_nothing_recorded_means_start_at_the_bottom(journal) -> None:
    st = status(journal)
    assert st["verified_up_to"] == "nothing yet"
    assert st["next"]["tier"] == "checks"
    assert "review_schematic" in st["next"]["how"]


def test_tiers_clear_in_order(journal) -> None:
    put(journal, "lib/ota", "checks", "review", "pass")
    put(journal, "lib/ota", "operating_point", "operating_point", "pass")
    put(journal, "lib/ota", "block_alone", "nominal", "pass")
    st = status(journal)
    assert st["verified_up_to"] == "block_alone"
    assert st["next"]["tier"] == "block_in_context"
    assert st["warnings"] == []


def test_a_result_above_an_uncleared_tier_is_flagged(journal) -> None:
    put(journal, "lib/ota", "checks", "review", "pass")
    put(journal, "lib/ota", "block_alone", "nominal", "pass")
    st = status(journal)
    assert st["verified_up_to"] == "checks"
    assert st["tiers"]["operating_point"]["status"] == "not run"
    assert any("stands on nothing checked" in w for w in st["warnings"])


def test_the_newest_result_of_a_check_wins(journal) -> None:
    put(journal, "lib/ota", "checks", "review", "open")
    assert status(journal)["tiers"]["checks"]["status"] == "open"
    put(journal, "lib/ota", "checks", "review", "accepted", source="designer",
        detail="the asymmetry is deliberate: it sets the offset trim range")
    st = status(journal)
    assert st["tiers"]["checks"]["status"] == "pass"
    assert st["tiers"]["checks"]["checks"][0]["source"] == "designer"


def test_any_failing_check_fails_the_tier(journal) -> None:
    put(journal, "lib/ota", "block_in_context", "pvt", "pass")
    put(journal, "lib/ota", "block_in_context", "monte_carlo", "fail")
    assert status(journal)["tiers"]["block_in_context"]["status"] == "fail"


def test_in_context_needs_both_pvt_and_monte_carlo(journal) -> None:
    for tier, check in (("checks", "review"), ("operating_point", "operating_point"),
                        ("block_alone", "nominal"), ("block_in_context", "pvt")):
        put(journal, "lib/ota", tier, check, "pass")
    st = status(journal)
    assert st["tiers"]["block_in_context"]["status"] == "incomplete"
    assert st["tiers"]["block_in_context"]["not_yet_run"] == ["monte_carlo"]
    assert st["verified_up_to"] == "block_alone"
    put(journal, "lib/ota", "block_in_context", "monte_carlo", "pass")
    assert status(journal)["verified_up_to"] == "block_in_context"
    assert status(journal)["next"]["tier"] == "layout"


def test_corners_on_the_ideal_bench_are_not_in_context(journal) -> None:
    put(journal, "lib/ota", "block_in_context", "pvt", "pass",
        detail="bench_tier=ideal; every spec met")
    assert any("ideal bench" in w for w in status(journal)["warnings"])


def test_a_system_has_only_its_integration_tier(journal) -> None:
    put(journal, "lib/adc", "integration", "system_model", "pass")
    st = status(journal, "lib/adc")
    assert st["kind"] == "system" and st["verified_up_to"] == "integration"
    assert st["next"] is None and st["warnings"] == []


@pytest.mark.parametrize("args", [
    ("", "checks", "review", "pass"),
    ("lib/ota", "silicon", "review", "pass"),
    ("lib/ota", "checks", "review", "great"),
    ("lib/ota", "checks", "", "pass"),
])
def test_bad_results_are_refused(args) -> None:
    with pytest.raises(tiers.TierError):
        tiers.make_result(*args)


def test_the_ledger_is_in_the_audit_report(journal) -> None:
    put(journal, "lib/ota", "block_in_context", "pvt", "fail",
        evidence="~/.bifrost/sim/ota_tb/pvt.txt")
    put(journal, "lib/ota", "checks", "review", "accepted", source="designer",
        detail="deliberate")
    report = build_audit(journal)
    assert report.measurements[0]["source"] == "~/.bifrost/sim/ota_tb/pvt.txt"
    assert "pvt: fail" in report.measurements[0]["what"]
    decision = report.decisions[-1]
    assert decision.kind == "verification" and decision.reason == "deliberate"
    assert "Numbers, and where they came from" in report.summary()


# ------------------------------------------------------------ integration
MODEL = {"snr_db": {"expected": 70, "tolerance": 1.5},
         "power_w": {"expected": 1e-3, "tolerance_pct": 10}}


def test_within_and_outside_the_model() -> None:
    out = tiers.compare_to_model({"snr_db": 67.0, "power_w": 1.05e-3}, MODEL)
    assert out["status"] == "fail" and out["outside"] == ["snr_db"]
    snr = out["metrics"]["snr_db"]
    assert snr["error"] == pytest.approx(-3) and snr["allowed"] == 1.5
    assert out["metrics"]["power_w"]["status"] == "within"
    assert out["metrics"]["power_w"]["allowed"] == pytest.approx(1e-4)


def test_a_metric_not_measured_is_incomplete() -> None:
    out = tiers.compare_to_model({"snr_db": 70.2}, MODEL)
    assert out["status"] == "incomplete" and out["not_measured"] == ["power_w"]


@pytest.mark.parametrize("model", [
    {}, {"snr_db": {"expected": 70}}, {"snr_db": {"tolerance": 1}},
    {"snr_db": {"expected": True, "tolerance": 1}}, {"snr_db": 70},
])
def test_no_tolerance_or_expectation_is_assumed(model) -> None:
    with pytest.raises(tiers.TierError):
        tiers.compare_to_model({"snr_db": 70}, model)


def test_locating_a_difference() -> None:
    low = {"verified_up_to": "block_alone"}
    done = {"verified_up_to": "block_in_context"}
    none = {"verified_up_to": "nothing yet"}
    assert tiers.locate([], {"a": low}) == []
    first = tiers.locate(["snr_db"], {"ota": low, "cmp": done, "ref": none})[0]
    assert "ota" in first and "ref" in first and "cmp" not in first
    assert "interfaces" in tiers.locate(["snr_db"], {"ota": done})[0]
    assert "blocks=" in tiers.locate(["snr_db"], {})[0]


# ------------------------------------------------------------------ tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv

    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "measurements", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    return srv


def feed(server, monkeypatch, text: str) -> None:
    monkeypatch.setattr(server.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=text, data=text.encode(),
                                                     frames=1))


NOMINAL = ("AGRES v=1 bench=agent_scratch/ota_tb_ideal\n"
           "ROW run=nominal status=ok dc_gain_db=52\nAGEND rows=1\n")
CORNERS = ("AGRES v=1 bench=agent_scratch/ota_tb_real tags=process,temp\n"
           "ROW run=tt_27C status=ok process=tt temp=27 dc_gain_db=52\n"
           "ROW run=ss_125C status=ok process=ss temp=125 dc_gain_db=49\n"
           "AGEND rows=2\n")
MC = ("AGRES v=1 bench=agent_scratch/ota_tb_real kind=mc variation=mismatch "
      "iterations=50\n"
      + "".join(f"ROW run=mc{i} status=ok iteration={i} dc_gain_db=52\n"
                for i in range(1, 51))
      + "AGEND rows=50\n")


def test_tools_fill_the_ledger(server, monkeypatch) -> None:
    feed(server, monkeypatch, NOMINAL)
    out = json.loads(server.read_sim_table("t", spec={"dc_gain_db": {"min": 50}},
                                           block="lib/ota"))
    assert out["recorded"]["tier"] == "block_alone"
    assert out["recorded"]["status"] == "pass"

    feed(server, monkeypatch, CORNERS)
    out = json.loads(server.summarise_corners("c", {"dc_gain_db": {"min": 50}},
                                              block="lib/ota"))
    assert out["recorded"]["check"] == "pvt" and out["recorded"]["status"] == "fail"

    feed(server, monkeypatch, MC)
    out = json.loads(server.summarise_monte_carlo("m", {"dc_gain_db": {"min": 50}},
                                                  block="lib/ota"))
    assert out["recorded"]["status"] == "open"      # no target: the designer judges
    out = json.loads(server.summarise_monte_carlo("m", {"dc_gain_db": {"min": 50}},
                                                  min_yield=0.99, block="lib/ota"))
    assert out["meets_min_yield"] is False          # 50/50 bounds at ~94 %
    out = json.loads(server.summarise_monte_carlo("m", {"dc_gain_db": {"min": 50}},
                                                  min_yield=0.9, block="lib/ota"))
    assert out["recorded"]["status"] == "pass"

    st = json.loads(server.verification_status("lib/ota"))
    assert st["verified_up_to"] == "nothing yet"     # checks never ran
    assert st["tiers"]["block_in_context"]["status"] == "fail"
    assert st["warnings"]
    summary = json.loads(server.verification_status())
    assert summary["blocks"][0]["block"] == "lib/ota"


def test_without_a_block_nothing_is_recorded(server, monkeypatch) -> None:
    feed(server, monkeypatch, NOMINAL)
    out = json.loads(server.read_sim_table("t", spec={"dc_gain_db": {"min": 50}}))
    assert "recorded" not in out
    assert json.loads(server.verification_status())["blocks"] == []


def test_record_tier_is_the_designers_statement(server) -> None:
    assert server.record_tier("lib/ota", "checks", "review", "accepted",
                              "  ").startswith("[bad_input]")
    assert server.record_tier("lib/ota", "checks", "review", "open",
                              "x").startswith("[bad_input]")
    assert server.record_tier("lib/ota", "nope", "review", "pass",
                              "x").startswith("[bad_input]")
    out = json.loads(server.record_tier(
        "lib/ota", "checks", "review", "accepted",
        "the mirror ratio is deliberate", evidence="review of 2026-12-04"))
    assert out["recorded"]["source"] == "designer"
    st = json.loads(server.verification_status("lib/ota"))
    assert st["verified_up_to"] == "checks"


def test_compare_to_model_records_integration(server, monkeypatch) -> None:
    server.SESSION.measurements["top"] = {"snr_db": 67.0, "power_w": 1e-3}
    for tier, check in (("checks", "review"), ("operating_point", "operating_point"),
                        ("block_alone", "nominal"), ("block_in_context", "pvt"),
                        ("block_in_context", "monte_carlo")):
        server.record_tier("lib/cmp", tier, check, "pass", "run by hand in ADE")
    out = json.loads(server.compare_to_model(MODEL, label="top", system="lib/adc",
                                             blocks=["lib/ota", "lib/cmp"]))
    assert out["status"] == "fail"
    assert out["blocks"] == {"lib/ota": "nothing yet", "lib/cmp": "block_in_context"}
    assert "lib/ota" in out["warning"] and "lib/ota" in out["locate"][0]
    assert out["recorded"]["tier"] == "integration"
    st = json.loads(server.verification_status("lib/adc"))
    assert st["kind"] == "system" and st["tiers"]["integration"]["status"] == "fail"


def test_compare_to_model_reads_a_table_row(server, monkeypatch) -> None:
    feed(server, monkeypatch,
         "AGRES v=1 bench=a/top_tb\nROW run=nominal status=ok snr_db=70.5 "
         "power_w=0.00098\nAGEND rows=1\n")
    out = json.loads(server.compare_to_model(MODEL, path="t"))
    assert out["status"] == "pass" and out["evidence"] == "t:nominal"
    assert server.compare_to_model(MODEL, path="t", run="x").startswith("[not_found]")
    assert server.compare_to_model(MODEL).startswith("[bad_input]")
    assert server.compare_to_model(MODEL, path="t", label="y").startswith("[bad_input]")
    assert server.compare_to_model({"snr_db": {"expected": 70}},
                                   path="t").startswith("[bad_input]")


def test_review_and_operating_point_record_their_tiers(server, monkeypatch) -> None:
    circuit = SimpleNamespace(summary=lambda: {"description": "a test circuit"})
    monkeypatch.setattr(server.SESSION, "read_circuit",
                        lambda lib, cell, view, **kw: (circuit, SimpleNamespace(exact=True)))
    monkeypatch.setattr(server, "run_review", lambda c, o: [])
    out = json.loads(server.review_schematic("lib", "ota", block="lib/ota"))
    assert out["recorded"]["tier"] == "checks"
    assert out["recorded"]["status"] == "pass"

    feed(server, monkeypatch,
         "OP M1 region=2 id=2e-05 gm=3e-04 gds=4e-06 vgs=0.6 vds=0.4 vdsat=0.1\n"
         "OPCOUNT 1\n")
    out = json.loads(server.check_operating_point("~/.bifrost/oppoint.txt",
                                                  block="lib/ota"))
    assert out["recorded"]["tier"] == "operating_point"
    feed(server, monkeypatch, "OPCOUNT 0\n")
    out = json.loads(server.check_operating_point("x", block="lib/ota"))
    assert out["recorded"]["status"] == "incomplete"
