"""SOS: wrapping version control is mostly about restraint.

The three rules here each come from a way this goes wrong: the exit code is
not the state, a check-in is the designer's statement and not an agent's, and
a comment that says nothing is worse than no comment because it looks like a
record.
"""

from __future__ import annotations

import pytest

from bifrost_mcp.sos import (
    CHECKINABLE,
    ObjectState,
    checkin_command,
    checkout_command,
    classify,
    confirm_transition,
    holder_of,
    parse_status,
    status_command,
    vet_comment,
)

STATUS = """\
  Object                                        Status
  ----------------------------------------------------------
  ota_2stage/schematic/sch.oa                   Checked Out by priya
  ota_2stage/symbol/symbol.oa                   Up to date
  ota_2stage/layout/layout.oa                   Locally Modified
  bias_gen/schematic/sch.oa                     Out of date
  scratch/notes.txt                             Unmanaged
"""


# ------------------------------------------------------------- classifying
@pytest.mark.parametrize("line,expected", [
    ("foo.oa  Checked Out by priya", "checked_out"),
    ("foo.oa  CheckedOut", "checked_out"),
    ("foo.oa  Up to date", "up_to_date"),
    ("foo.oa  Locally Modified", "modified"),
    ("foo.oa  Out of date", "stale"),
    ("foo.oa  Unmanaged", "unmanaged"),
    ("foo.oa  Not managed", "unmanaged"),
    ("foo.oa  Merge conflict", "conflict"),
])
def test_the_states_that_matter_are_recognised(line, expected) -> None:
    assert classify(line) == expected


def test_longer_spellings_win() -> None:
    """"Locally modified" must not be read as "modified" losing the locally,
    and "not managed" must not be read as "managed"."""
    assert classify("x  Locally Modified") == "modified"
    assert classify("x  Not managed") == "unmanaged"


def test_an_unrecognised_line_is_not_guessed_at() -> None:
    assert classify("x  Frobnicated") == "unknown"


# ---------------------------------------------------------------- parsing
def test_status_output_becomes_states() -> None:
    found = {s.path: s for s in parse_status(STATUS)}
    assert found["ota_2stage/schematic/sch.oa"].state == "checked_out"
    assert found["ota_2stage/symbol/symbol.oa"].state == "up_to_date"
    assert found["bias_gen/schematic/sch.oa"].state == "stale"


def test_who_holds_the_lock_is_reported() -> None:
    """"Already checked out" is not actionable. "held by priya" is."""
    found = {s.path: s for s in parse_status(STATUS)}
    assert found["ota_2stage/schematic/sch.oa"].holder == "priya"


@pytest.mark.parametrize("line,who", [
    ("sch.oa  Checked Out by priya", "priya"),
    ("sch.oa  Checked Out (r.patel)", "r.patel"),
    ("sch.oa  Checked Out", ""),
])
def test_holder_is_read_from_either_spelling(line, who) -> None:
    assert holder_of(line) == who


def test_headers_and_rules_are_not_objects() -> None:
    paths = [s.path for s in parse_status(STATUS)]
    assert not any(p.lower().startswith(("object", "---", "===")) for p in paths)
    assert len(paths) == 5


@pytest.mark.parametrize("junk", ["", "   ", "sos: command not found", "----"])
def test_unparseable_output_yields_nothing_rather_than_guesses(junk) -> None:
    assert parse_status(junk) == []


# --------------------------------------------------------------- commands
def test_paths_are_quoted() -> None:
    """A cellview path with a space must not become two arguments."""
    cmd = status_command("sos", "/proj/my runs/ota")
    assert "'/proj/my runs/ota'" in cmd


def test_dry_run_is_passed_to_sos_rather_than_simulated() -> None:
    """What comes back should be what SOS says it would do, not a guess."""
    assert "-dryrun" in checkout_command("sos", "/p/x", dry_run=True)
    assert "-dryrun" not in checkout_command("sos", "/p/x", dry_run=False)
    assert "-dryrun" in checkin_command("sos", "/p/x", "a real comment")


def test_a_site_specific_command_is_honoured() -> None:
    assert checkout_command("/site/bin/sos-wrap", "/p/x").startswith(
        "/site/bin/sos-wrap co")


# ------------------------------------------------------------- the comment
@pytest.mark.parametrize("bad", ["", "   ", ".", "wip", "WIP", "fix", "update",
                                 "edits", "changes"])
def test_a_comment_that_says_nothing_is_refused(bad: str) -> None:
    """Six months on, the history is the only record of why a device changed.

    "wip" is what gets typed when a tool demands a comment and the person has
    stopped reading, and it looks like a record without being one.
    """
    with pytest.raises(ValueError, match="says nothing"):
        vet_comment(bad)


@pytest.mark.parametrize("good", [
    "widened M1/M2 to 4u for input-referred noise",
    "mirror ratio rebuilt from unit devices after review",
])
def test_a_real_comment_is_accepted(good: str) -> None:
    vet_comment(good)


# ------------------------------------------ the exit code is not the state
def test_a_confirmed_transition_is_reported_as_confirmed() -> None:
    after = ObjectState("sch.oa", "checked_out")
    ok, note = confirm_transition(ObjectState("sch.oa", "up_to_date"),
                                  after, "checked_out")
    assert ok and "confirmed" in note


def test_success_that_did_not_happen_is_caught() -> None:
    """`sos co` returning zero does not mean the lock was taken.

    Already held elsewhere, a stale cache, a link present without the lock
    behind it -- all return success and leave the object untouched.
    """
    ok, note = confirm_transition(
        ObjectState("sch.oa", "up_to_date"),
        ObjectState("sch.oa", "checked_out", holder="priya"),
        "checked_out")
    assert ok           # it is checked out, and the holder is reported

    ok, note = confirm_transition(
        ObjectState("sch.oa", "up_to_date"),
        ObjectState("sch.oa", "up_to_date"), "checked_out")
    assert not ok
    assert "returned success" in note and "Nothing has been assumed" in note


def test_a_state_that_cannot_be_read_back_is_not_a_success() -> None:
    ok, note = confirm_transition(ObjectState("x", "up_to_date"), None,
                                  "checked_out")
    assert not ok and "cannot be read back" in note


def test_only_sensible_states_can_be_checked_in() -> None:
    assert "checked_out" in CHECKINABLE and "modified" in CHECKINABLE
    assert "up_to_date" not in CHECKINABLE and "unmanaged" not in CHECKINABLE
