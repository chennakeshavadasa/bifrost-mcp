"""Licences: counting them, and telling a queue from a hang.

The second half is the one that earns its keep. A simulator queued for a token
produces no output and no error -- it sits there, looking exactly like a hung
run, a slow machine or a stalled network. Diagnosing that wrong leads to
killing a job that was about to start, or retrying one that is already queued
and taking a second place in the queue behind the first.
"""

from __future__ import annotations

import pytest

from bifrost_mcp.licenses import (
    advise,
    denied_a_licence,
    find,
    parse_lmstat,
    summarise,
    waiting_for_licence,
)
from bifrost_mcp.simcheck import check_log

LMSTAT = '''lmutil - Copyright (c) 1989-2023 Flexera. All Rights Reserved.
Flexible License Manager status on Fri 12/5/2026 10:31

License server status: 5280@licsrv1
  licsrv1: license server UP (MASTER) v11.19.0

Vendor daemon status (on licsrv1):
     cdslmd: UP v11.19.0

Feature usage info:

Users of Virtuoso_Schematic_Editor_XL:  (Total of 10 licenses issued;  Total of 7 licenses in use)

  "Virtuoso_Schematic_Editor_XL" v23.1, vendor: cdslmd, expiry: permanent
  floating license

    alice host1 /dev/tty (v23.1) (licsrv1/5280 101), start Fri 12/5 9:12
    bob host2 /dev/tty (v23.1) (licsrv1/5280 102), start Fri 12/5 9:30, 6 licenses

Users of Spectre_MMSIM_Base:  (Total of 4 licenses issued;  Total of 4 licenses in use)

  "Spectre_MMSIM_Base" v23.1, vendor: cdslmd, expiry: permanent
  floating license

    carol host3 /dev/tty (v23.1) (licsrv1/5280 201), start Fri 12/5 8:00
    dave host4 /dev/tty (v23.1) (licsrv1/5280 202), start Fri 12/5 8:30, 3 licenses
    erin host5 /dev/tty (v23.1) (licsrv1/5280 203), start Fri 12/5 10:20 (queued)

Users of Nonexistent_Feature:  (Error: 1 licenses, unsupported by licensed server)
'''


@pytest.fixture
def features():
    return parse_lmstat(LMSTAT)


# ----------------------------------------------------------------- counting
def test_features_and_their_counts_are_read(features) -> None:
    assert len(features) == 3
    virtuoso = find(features, "Virtuoso_Schematic_Editor_XL")
    assert (virtuoso.issued, virtuoso.in_use, virtuoso.free) == (10, 7, 3)


def test_a_user_holding_several_tokens_is_counted_as_several(features) -> None:
    """FlexLM writes ", 6 licenses" on one line.

    Missing that undercounts a heavy user badly: bob looks like one token out
    of seven rather than six, and the arithmetic stops matching the header.
    """
    virtuoso = find(features, "Virtuoso_Schematic_Editor_XL")
    assert any("bob@host2 (6 tokens)" == u for u in virtuoso.users)
    assert sum(
        int(u.split("(")[1].split()[0]) if "(" in u else 1
        for u in virtuoso.users
    ) == virtuoso.in_use


def test_a_queued_user_is_not_counted_as_holding_one(features) -> None:
    spectre = find(features, "Spectre_MMSIM_Base")
    assert spectre.queued == 1
    assert any("[queued]" in u for u in spectre.users)


def test_an_exhausted_feature_knows_it(features) -> None:
    assert find(features, "Spectre_MMSIM_Base").exhausted
    assert not find(features, "Virtuoso_Schematic_Editor_XL").exhausted


def test_a_server_error_is_kept_rather_than_read_as_zero(features) -> None:
    """"No licences" and "the server could not tell us" are different."""
    broken = find(features, "Nonexistent_Feature")
    assert broken.error
    assert not advise(features, "Nonexistent_Feature")["known"]


def test_feature_names_can_be_given_loosely(features) -> None:
    """Nobody types "Spectre_MMSIM_Base" from memory."""
    assert find(features, "spectre").name == "Spectre_MMSIM_Base"
    assert find(features, "SPECTRE").name == "Spectre_MMSIM_Base"


@pytest.mark.parametrize("junk", ["", "   ", "lmstat: cannot connect", "garbage"])
def test_unparseable_output_yields_nothing_rather_than_guesses(junk) -> None:
    assert parse_lmstat(junk) == []


# ------------------------------------------------------------------ advice
def test_it_says_whether_the_runs_can_start(features) -> None:
    assert advise(features, "Virtuoso_Schematic_Editor_XL", 3)["can_start"]
    assert not advise(features, "Virtuoso_Schematic_Editor_XL", 4)["can_start"]


def test_being_unable_to_start_names_who_is_holding_them(features) -> None:
    """"No licences free" is not actionable. "dave has three" is."""
    advice = advise(features, "spectre", 1)["advice"]
    assert "carol@host3" in advice and "dave@host4" in advice


def test_an_unknown_feature_is_not_reported_as_zero_free(features) -> None:
    answer = advise(features, "Nothing_Like_This", 1)
    assert answer["known"] is False
    assert "can_start" not in answer


def test_the_summary_leads_with_what_is_exhausted(features) -> None:
    assert "Spectre_MMSIM_Base (0 of 4 free)" in summarise(features)


def test_nothing_exhausted_says_so(features) -> None:
    free = [f for f in features if not f.exhausted and not f.error]
    assert "none exhausted" in summarise(free)


# ------------------------------------------------- a queue is not a hang
@pytest.mark.parametrize("line", [
    "INFO: Waiting for license Spectre_MMSIM_Base...",
    "waiting for a license",
    "License queued",
    "queued for a license",
    "Retrying license checkout",
    "blocked waiting for license",
])
def test_waiting_is_recognised(line: str) -> None:
    assert waiting_for_licence(line)


@pytest.mark.parametrize("line", [
    "ERROR: license checkout failed for Spectre",
    "license denied",
    "all licenses in use",
    "Cannot checkout Spectre_MMSIM_Base license",
])
def test_refusal_is_recognised_and_is_not_waiting(line: str) -> None:
    assert denied_a_licence(line)


@pytest.mark.parametrize("line", [
    "ocean> run()", "Simulation complete", "waiting for the transient to settle",
])
def test_ordinary_lines_are_not_mistaken_for_a_licence_wait(line: str) -> None:
    assert not waiting_for_licence(line)
    assert not denied_a_licence(line)


def test_a_queued_run_is_not_reported_as_hung() -> None:
    health = check_log("ocean> run()\nINFO: Waiting for license Spectre...\n")
    assert health.waiting_for_licence
    assert not health.finished
    verdict = health.verdict
    assert "queued for a licence" in verdict
    assert "not a hung run" in verdict
    assert "do not start another" in verdict.lower()


def test_a_run_that_waited_and_then_failed_is_not_called_queued() -> None:
    """Logs hold both. Calling that queued leaves an agent waiting forever."""
    health = check_log(
        "INFO: waiting for license...\nERROR: license checkout failed\n")
    assert not health.waiting_for_licence
    assert "queued for a licence" not in health.verdict


def test_an_unfinished_run_with_a_real_stopper_says_what_it_was() -> None:
    """Not "still running" when the log already says it died."""
    health = check_log("ocean> run()\nfailed to converge at t=1n\n")
    assert "The solver gave up" in health.verdict
    assert "still running" not in health.verdict


def test_an_unfinished_run_with_no_stopper_is_still_just_unfinished() -> None:
    """The unfinished finding must not become its own evidence.

    It is inserted for every log without a completion marker, so treating it
    as proof the run died would call every in-progress run dead.
    """
    health = check_log("ocean> run()\n")
    assert "still running" in health.verdict


def test_a_clean_run_is_unaffected_by_any_of_this() -> None:
    health = check_log("ocean> run()\nSimulation complete\n")
    assert health.usable and not health.waiting_for_licence
