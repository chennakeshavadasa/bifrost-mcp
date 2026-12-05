"""Topology options (H3): ranked candidates with reasons, and the designer's pick."""

from __future__ import annotations

import json

import pytest
from bifrost_mcp import audit
from bifrost_mcp.journal import Journal
from bifrost_mcp.options import (
    BY_KEY,
    LIBRARY,
    intrinsic_gain_needed,
    rank_topologies,
)


def keys(result: dict) -> list[str]:
    return [c["topology"] for c in result["candidates"]]


def rejected(result: dict) -> dict[str, list[str]]:
    return {r["topology"]: r["because"] for r in result["rejected"]}


# --------------------------------------------------------------- the physics
def test_a_tall_stack_cannot_swing_on_a_low_supply() -> None:
    out = rank_topologies({"output_swing_v": {"min": 0.6}}, vdd=0.9)
    assert keys(out)[0] == "two_stage"
    assert "telescopic" in rejected(out)
    assert any("swing" in why for why in rejected(out)["folded_cascode"])


def test_an_inverter_needs_two_thresholds_under_the_rail() -> None:
    low = rank_topologies({}, vdd=0.9)
    assert any("bias" in why for why in rejected(low)["inverter"])
    high = rank_topologies({}, vdd=1.2)
    assert "inverter" not in rejected(high)


def test_noise_and_power_favour_current_reuse() -> None:
    out = rank_topologies({"input_noise_v_rthz": {"max": 5e-9},
                           "power_w": {"max": 1e-4}}, vdd=1.2)
    top = out["candidates"][0]
    assert top["topology"] == "inverter"
    assert any("noise" in why for why in top["why"])


def test_an_input_range_to_ground_picks_a_pmos_pair() -> None:
    out = rank_topologies({"input_cm_v": {"min": 0.0, "max": 0.4}}, vdd=1.8)
    assert out["candidates"], out["headline"]
    for cand in out["candidates"]:
        if cand["topology"] != "inverter":
            assert cand["estimates"]["input_pair"] == "pmos"
    assert "inverter" in rejected(out)
    assert "telescopic" in rejected(out)


def test_a_gain_shortfall_names_the_intrinsic_gain_it_would_take() -> None:
    out = rank_topologies({"dc_gain_db": {"min": 60}}, vdd=1.8)
    why = rejected(out)["telescopic"][0]
    assert "gm/gds of about 45" in why
    overridden = rank_topologies({"dc_gain_db": {"min": 60}}, vdd=1.8,
                                 assumptions={"intrinsic_gain": 45})
    assert "telescopic" in keys(overridden)


def test_a_small_shortfall_is_a_concern_not_a_rejection() -> None:
    # telescopic at gm/gds 20 is about 46 dB; 50 dB is within the slack.
    out = rank_topologies({"dc_gain_db": {"min": 50}}, vdd=1.8)
    tele = next(c for c in out["candidates"] if c["topology"] == "telescopic")
    assert any("short of dc_gain_db" in c for c in tele["concerns"])


def test_intrinsic_gain_needed_inverts_the_gain_estimate() -> None:
    for top in LIBRARY:
        needed = intrinsic_gain_needed(top, 50.0)
        assert top.gain(needed) == pytest.approx(10 ** 2.5, rel=1e-6)


# ------------------------------------------------------- the ranking contract
def test_two_or_three_candidates_and_every_one_has_reasons() -> None:
    out = rank_topologies({"dc_gain_db": {"min": 35}}, vdd=1.8, count=5)
    assert 2 <= len(out["candidates"]) <= 3
    assert [c["rank"] for c in out["candidates"]] == list(
        range(1, len(out["candidates"]) + 1))
    for cand in out["candidates"]:
        assert cand["why"] and cand["costs"] and cand["risks"]
        assert cand["verify_first"]
    for rej in out["rejected"]:
        assert rej["because"], rej


def test_impossible_specs_say_so_rather_than_returning_nothing() -> None:
    out = rank_topologies({"output_swing_v": {"min": 2.0}}, vdd=1.0)
    assert out["candidates"] == []
    assert "no structure" in out["headline"]
    assert len(out["rejected"]) == len(LIBRARY)


def test_unknown_metrics_are_reported_not_dropped() -> None:
    out = rank_topologies({"slew_v_per_s": {"min": 1e7}}, vdd=1.8)
    assert out["ignored_metrics"] == ["slew_v_per_s"]


def test_a_tight_offset_adds_the_right_dynamic_technique() -> None:
    spec = {"offset_v": {"max": 2e-4}}
    clocked = rank_topologies(spec, vdd=1.8, clocked=True)
    continuous = rank_topologies(spec, vdd=1.8, clocked=False)
    assert all(c["add"]["technique"] == "auto-zero" for c in clocked["candidates"])
    assert all(c["add"]["technique"] == "chopper" for c in continuous["candidates"])
    loose = rank_topologies({"offset_v": {"max": 5e-3}}, vdd=1.8)
    assert all("add" not in c for c in loose["candidates"])


def test_the_answer_is_deterministic_and_states_its_assumptions() -> None:
    spec = {"dc_gain_db": {"min": 40}, "power_w": {"max": 1e-3}}
    assert rank_topologies(spec, vdd=1.8) == rank_topologies(spec, vdd=1.8)
    out = rank_topologies(spec, vdd=1.8, assumptions={"vov": 0.1, "bogus": 3})
    assert out["assumptions"]["vov"] == 0.1
    assert "bogus" not in out["assumptions"]
    assert "not process data" in out["note"]


def test_a_nonsense_supply_is_refused() -> None:
    with pytest.raises(ValueError):
        rank_topologies({}, vdd=0)


def test_the_library_covers_the_methodology_slide() -> None:
    """H3 on the slide: inverter-based, cascode, two-stage, folded cascode."""
    assert {"inverter", "telescopic", "two_stage", "folded_cascode"} <= set(BY_KEY)


# --------------------------------------------------------- the designer's pick
@pytest.fixture
def server_with_journal(tmp_path, monkeypatch):
    from bifrost_mcp import server

    journal = Journal(tmp_path / "s.jsonl")
    monkeypatch.setattr(server.SESSION, "journal", journal)
    monkeypatch.setattr(server.SESSION, "topology_choices", {})
    return server, journal


def test_the_choice_is_recorded_with_its_reason(server_with_journal) -> None:
    server, journal = server_with_journal
    out = json.loads(server.choose_topology(
        "lna_ota", "folded_cascode", "input must reach ground",
        alternatives=["two_stage"]))
    assert out["recorded"]["topology"] == "folded_cascode"
    report = audit.build(journal)
    decision = next(d for d in report.decisions if d.kind == "topology")
    assert decision.what == "lna_ota: folded_cascode"
    assert decision.reason == "input must reach ground"
    assert "two_stage" in decision.evidence


def test_a_choice_without_a_reason_is_refused(server_with_journal) -> None:
    server, journal = server_with_journal
    out = server.choose_topology("lna_ota", "telescopic", "   ")
    assert out.startswith("[bad_input]")
    assert audit.build(journal).decisions == []


def test_the_tool_returns_json(server_with_journal) -> None:
    server, _ = server_with_journal
    out = json.loads(server.topology_options({"dc_gain_db": {"min": 40}}, 1.8))
    assert out["candidates"]
