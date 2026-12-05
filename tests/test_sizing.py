"""Sizing proposals: executable changes with the trade-off named."""

from __future__ import annotations

import pytest
from test_topology import OTA_5T

from bifrost_mcp.review import review
from bifrost_mcp.sizing import (
    Candidate,
    GOALS,
    pareto,
    propose,
    summarise,
    sweep_plan,
)
from bifrost_mcp.topology import Circuit


@pytest.fixture
def circuit() -> Circuit:
    return Circuit.from_netlist(OTA_5T)


def kinds(proposals) -> set[str]:
    return {p.kind for p in proposals}


@pytest.mark.parametrize("goal", sorted(GOALS))
def test_every_goal_produces_something_usable(circuit: Circuit, goal: str) -> None:
    proposals = propose(circuit, goal, findings=review(circuit))
    for proposal in proposals:
        assert proposal.rationale
        assert proposal.costs or proposal.confidence
        for instance, param, value in proposal.changes:
            assert instance in circuit.devices
            assert param in ("w", "l", "nf", "m")
            assert value != ""


def test_an_unknown_goal_lists_the_known_ones(circuit: Circuit) -> None:
    with pytest.raises(ValueError, match="gain"):
        propose(circuit, "make it better")


def test_gain_lengthens_and_holds_gm(circuit: Circuit) -> None:
    """Width must scale with length, or gm drops and the gain does not come."""
    proposal = [p for p in propose(circuit, "gain", factor=2.0)
                if p.kind == "lengthen_at_constant_gm"][0]
    changes = {(i, p): v for i, p, v in proposal.changes}
    assert changes[("M1", "l")] == "240n"       # 120n x 2
    assert changes[("M1", "w")] == "2.4u"       # 1.2u x 2, so W/L is unchanged
    assert "6.0 dB" in proposal.expect["dc_gain_db"]
    assert "bandwidth" in proposal.costs


def test_gain_also_suggests_the_structural_answer(circuit: Circuit) -> None:
    proposals = propose(circuit, "gain")
    cascode = [p for p in proposals if p.kind == "cascode_the_load"][0]
    assert cascode.changes == [], "a schematic change, so nothing is staged"
    assert "swing" in cascode.costs


def test_bandwidth_prefers_current_over_shortening(circuit: Circuit) -> None:
    proposals = propose(circuit, "bandwidth")
    assert proposals[0].kind == "more_tail_current"
    shorten = [p for p in proposals if p.kind == "shorten_the_pair"][0]
    assert "wrong one for an input pair" in shorten.rationale
    assert "Prefer the tail-current route" in shorten.costs


def test_noise_grows_area_and_says_what_it_costs(circuit: Circuit) -> None:
    proposal = propose(circuit, "noise", factor=2.0)[0]
    changes = {(i, p) for i, p, _ in proposal.changes}
    assert ("M1", "w") in changes and ("M1", "l") in changes
    assert "flicker_noise" in proposal.expect
    assert "capacitance" in proposal.costs


def test_matching_copies_the_reference_geometry() -> None:
    netlist = [line.replace("I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4",
                            "I M2 pdk_lib/nmos_lvt w=2.4u l=120n nf=2")
               for line in OTA_5T]
    circuit = Circuit.from_netlist(netlist)
    proposal = [p for p in propose(circuit, "matching")
                if p.kind == "match_the_pair"][0]
    changes = {(i, p): v for i, p, v in proposal.changes}
    assert changes[("M2", "w")] == "1.2u" and changes[("M2", "nf")] == "4"
    assert proposal.confidence.startswith("high")


def test_power_and_bandwidth_move_in_opposite_directions(circuit: Circuit) -> None:
    faster = propose(circuit, "bandwidth")[0]
    cheaper = propose(circuit, "power")[0]
    assert faster.devices == cheaper.devices == ["M5"]
    assert "up" in faster.expect["ugbw_hz"] and "down" in cheaper.expect["ugbw_hz"]


# -- findings become changes ------------------------------------------------
def test_fix_turns_a_mirror_finding_into_unit_devices() -> None:
    netlist = [line.replace("I M4 pdk_lib/pmos_lvt w=2.0u",
                            "I M4 pdk_lib/pmos_lvt w=2.6u")
               for line in OTA_5T]
    circuit = Circuit.from_netlist(netlist)
    proposal = [p for p in propose(circuit, "fix", findings=review(circuit))
                if p.kind == "rebuild_mirror_from_unit_devices"][0]
    changes = {(i, p): v for i, p, v in proposal.changes}
    assert changes[("M4", "w")] == "2.0u", "same unit device as the reference"
    assert int(changes[("M4", "nf")]) >= 4
    assert "rounded" in proposal.costs


def test_fix_with_no_findings_proposes_nothing(circuit: Circuit) -> None:
    assert propose(circuit, "fix", findings=[]) == []


def test_the_summary_carries_the_caveat(circuit: Circuit) -> None:
    out = summarise(propose(circuit, "gain"), "gain")
    assert "Simulate" in out["caveat"]
    assert "tx_begin" in out["how_to_apply"]
    assert out["goal_means"]


# -- sweeps -----------------------------------------------------------------
def test_a_sweep_scales_the_parameter_on_every_instance(circuit: Circuit) -> None:
    plan = sweep_plan(circuit, ["M1", "M2"], "l", [1, 2, 4])
    assert [c.label for c in plan] == ["lx1", "lx2", "lx4"]
    assert dict((i, v) for i, _, v in plan[1].changes) == {"M1": "240n", "M2": "240n"}


def test_a_sweep_on_an_unknown_instance_is_refused(circuit: Circuit) -> None:
    with pytest.raises(ValueError, match="M99"):
        sweep_plan(circuit, ["M99"], "l", [1, 2])


def test_a_sweep_on_a_non_numeric_parameter_says_so(circuit: Circuit) -> None:
    circuit.devices["M1"].params["l"] = "Lmin*2"
    with pytest.raises(ValueError, match="no numeric"):
        sweep_plan(circuit, ["M1"], "l", [1, 2])


# -- pareto -----------------------------------------------------------------
def _candidates() -> list[Candidate]:
    return [
        Candidate("lx1", [], {"gain": 48.0, "bw": 9.0e6, "area": 10}),
        Candidate("lx2", [], {"gain": 54.0, "bw": 7.0e6, "area": 20}),
        Candidate("lx4", [], {"gain": 58.0, "bw": 4.0e6, "area": 40}),
        Candidate("bad", [], {"gain": 47.0, "bw": 6.0e6, "area": 25}),
    ]


def test_a_dominated_candidate_is_dropped() -> None:
    """'bad' is worse than lx1 on every count, so it is not a choice."""
    out = pareto(_candidates(), {"gain": "max", "bw": "max", "area": "min"})
    assert out["dominated"] == ["bad"]
    assert {c["label"] for c in out["front"]} == {"lx1", "lx2", "lx4"}


def test_a_real_trade_keeps_every_option() -> None:
    out = pareto(_candidates()[:3], {"gain": "max", "bw": "max"})
    assert len(out["front"]) == 3
    assert "do not pick" in out["note"]


def test_one_objective_collapses_to_the_best() -> None:
    out = pareto(_candidates(), {"gain": "max"})
    assert [c["label"] for c in out["front"]] == ["lx4"]


def test_a_candidate_missing_a_metric_is_skipped_not_guessed() -> None:
    candidates = _candidates() + [Candidate("untested", [], {"gain": 99.0})]
    out = pareto(candidates, {"gain": "max", "bw": "max", "area": "min"})
    assert out["skipped_missing_metrics"] == ["untested"]
    assert "untested" not in [c["label"] for c in out["front"]]


def test_a_bad_direction_is_refused() -> None:
    with pytest.raises(ValueError, match="'max' or 'min'"):
        pareto(_candidates(), {"gain": "bigger"})
