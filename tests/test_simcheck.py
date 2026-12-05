"""The monitor: alive, converged, settled -- asked before any number is read."""

from __future__ import annotations

import math

from bifrost_mcp.simcheck import check_log, settled

CLEAN = """
Reading models from /proj/pdk/models.scs
DC simulation time: 0.4 s
AC analysis from 1 Hz to 1 GHz
Total time required: 3.2 s
AG_OCEAN_DONE
"""


def kinds(health) -> set[str]:
    return {f.kind for f in health.findings}


def test_a_clean_run_is_usable() -> None:
    health = check_log(CLEAN)
    assert health.finished and health.usable
    assert "results can be read" in health.verdict


def test_a_run_still_going_is_not_usable() -> None:
    health = check_log("Starting transient\nstep 400 of 10000\n")
    assert not health.finished and not health.usable
    assert "sim_unfinished" in kinds(health)
    assert "Do not read results yet" in health.verdict


def test_a_convergence_failure_poisons_the_results() -> None:
    health = check_log(CLEAN + "ERROR: no convergence at time 1.2e-9\n")
    assert health.finished and not health.usable
    assert "sim_convergence" in kinds(health)
    assert "meaningless" in [f.detail for f in health.findings
                             if f.kind == "sim_convergence"][0]


def test_a_singular_matrix_is_explained() -> None:
    health = check_log(CLEAN + "Error: matrix is singular\n")
    detail = [f.detail for f in health.findings if f.kind == "sim_singular"][0]
    assert "floating node" in detail


def test_a_missing_licence_is_called_what_it_is() -> None:
    assert "sim_license" in kinds(check_log("ERROR: license checkout failed\n"))


def test_a_missing_model_file_is_caught() -> None:
    health = check_log(CLEAN + "cannot find model file tt\n")
    assert "sim_model_file" in kinds(health)


def test_a_tiny_timestep_is_caught() -> None:
    assert "sim_timestep" in kinds(check_log(CLEAN + "time step too small\n"))


def test_a_floating_node_is_only_a_notice() -> None:
    health = check_log(CLEAN + "Warning: node vx floating\n")
    assert health.usable, "a warning should not invalidate the run"
    assert "sim_floating_node" in kinds(health)


def test_an_unsolved_operating_point_is_mentioned() -> None:
    health = check_log(CLEAN + "operating point not converged\n")
    assert "sim_op_point" in kinds(health)


def test_error_lines_are_collected_for_the_reader() -> None:
    health = check_log(CLEAN + "ERROR: thing one\nfatal: thing two\n")
    assert len(health.errors) >= 2
    assert any("thing one" in line for line in health.errors)


def test_several_completion_markers_are_understood() -> None:
    for marker in ("AG_OCEAN_DONE", "Simulation complete", "Total time required: 1 s"):
        assert check_log(f"work\n{marker}\n").finished, marker


# -- settling ---------------------------------------------------------------
def test_a_flat_tail_counts_as_settled() -> None:
    ok, why = settled([1.0 + 1e-9 * math.sin(i) for i in range(200)])
    assert ok and "settled" in why


def test_a_still_moving_tail_does_not() -> None:
    ok, why = settled([1.0 + 0.5 * math.exp(-i / 40) for i in range(100)])
    assert not ok
    assert "still moving" in why


def test_too_few_points_is_said_not_guessed() -> None:
    ok, why = settled([1.0, 1.0, 1.0])
    assert not ok and "too few points" in why


def test_a_slow_drift_is_caught_even_though_it_looks_flat() -> None:
    """The classic: a transient that looks converged and is not."""
    ok, _ = settled([1.0 + 0.002 * i for i in range(200)], tolerance=1e-3)
    assert not ok
