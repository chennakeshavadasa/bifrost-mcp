"""Safety rails: stop, rate limiting, the allowlist and the content filter."""

from __future__ import annotations

import pytest

from bifrost_mcp.config import Config
from bifrost_mcp.errors import PolicyViolation, RateLimited, StoppedByUser
from bifrost_mcp.guard import Guard


def test_stop_halts_and_resume_clears() -> None:
    guard = Guard(Config())
    guard.check_stop()
    guard.stop("operator pressed stop")
    assert guard.stopped
    with pytest.raises(StoppedByUser, match="operator"):
        guard.check_stop()
    with pytest.raises(StoppedByUser):
        guard.charge()
    guard.resume()
    guard.check_stop()


def test_rate_limit_bites_then_the_window_slides() -> None:
    cfg = Config()
    cfg.safety.actions_per_minute = 5
    guard = Guard(cfg)
    for _ in range(5):
        guard.charge()
    with pytest.raises(RateLimited, match="limit is 5"):
        guard.charge()
    guard._events.clear()          # stand in for a minute passing
    guard.charge()


def test_a_costly_action_is_charged_in_full() -> None:
    cfg = Config()
    cfg.safety.actions_per_minute = 10
    guard = Guard(cfg)
    guard.charge(cost=9)
    with pytest.raises(RateLimited):
        guard.charge(cost=2)


@pytest.mark.parametrize("text", [
    'ddDeleteObj(x)', 'dbDeleteObject(inst)', 'deleteCellView(cv)',
    'system("rm -rf /proj")', "HIQUIT()", "ddDeleteLib(l)",
])
def test_destructive_text_is_refused_case_insensitively(text: str) -> None:
    guard = Guard(Config())
    with pytest.raises(PolicyViolation):
        guard.vet_text(text)


def test_ordinary_skill_passes_the_filter() -> None:
    guard = Guard(Config())
    for text in ['ag_getSch("lib" "cell")', 'ag_setParam("s" "c" "M1" "w" "2u")',
                 'ag_cat("/tmp/x.log")']:
        guard.vet_text(text)


def test_the_write_allowlist_is_exact() -> None:
    cfg = Config()
    cfg.safety.write_libs = ["agent_scratch"]
    guard = Guard(cfg)
    guard.vet_write_lib("agent_scratch")
    for near_miss in ("agent_scratch2", "Agent_Scratch", "demo_lib", ""):
        with pytest.raises(PolicyViolation, match="allowlist"):
            guard.vet_write_lib(near_miss)


def test_confirmation_is_required_until_switched_off() -> None:
    cfg = Config()
    guard = Guard(cfg)
    with pytest.raises(PolicyViolation, match="confirm"):
        guard.vet_confirm(False, "set_param")
    guard.vet_confirm(True, "set_param")
    cfg.safety.confirm_writes = False
    guard.vet_confirm(False, "set_param")


def test_zero_turns_the_rate_limit_off_but_not_the_stop() -> None:
    cfg = Config()
    cfg.safety.actions_per_minute = 0
    guard = Guard(cfg)
    for _ in range(10_000):
        guard.charge()
    assert not guard._events            # nothing counted when it is off
    guard.stop("operator pressed stop")
    with pytest.raises(StoppedByUser):
        guard.charge()
