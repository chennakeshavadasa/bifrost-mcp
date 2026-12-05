"""Dialogs: find them from facts, and refuse to answer the dangerous ones.

A modal form is how an agent driving Virtuoso over VNC dies -- SKILL goes in,
nothing comes back, and it looks exactly like a slow machine. The previous
answer was OCR plus a guessed click, which guesses twice: at what the dialog
says and at where its buttons are. These tests cover the replacement, and the
one that matters most is at the bottom: a dialog about saving or discarding is
never answered automatically, in either direction.
"""

from __future__ import annotations

import pytest

from bifrost_mcp.dialogs import (
    Window,
    button_safety,
    classify,
    find_dialogs,
    parse_wmctrl,
    parse_xwininfo,
    summarise,
)

SCREEN = (1280, 1024)

XWININFO = '''xwininfo: Window id: 0x1a3 (the root window) "X"

  Root window id: 0x1a3 (the root window) "X"
  Parent window id: 0x0 (none)
     7 children:
     0x400009 "icfb - Log: /home/u/CDS.log": ("Virtuoso" "Virtuoso")  1280x400+0+624  +0+624
     0x600001 (has no name): ()  1x1+0+0  +0+0
     0xa00003 "Save Changes": ("Virtuoso" "Virtuoso")  400x150+440+437  +440+437
     0xb00002 "Schematic Editor XL Editing: mylib ota schematic": ("Virtuoso" "Virtuoso")  1000x800+40+40  +40+40
     0xc00004 "AGENT_PX": ("XTerm" "XTerm")  720x480+10+10  +10+10
     0xd00005 "Error": ("Virtuoso" "Virtuoso")  360x140+460+442  +460+442
     0xe00006 (has no name): ()  120x24+-8+-8  +-8+-8
'''


def windows():
    return parse_xwininfo(XWININFO)


# ------------------------------------------------------------- parsing
def test_xwininfo_is_parsed_into_windows() -> None:
    ws = windows()
    assert len(ws) == 7
    by_title = {w.title: w for w in ws if w.title}
    save = by_title["Save Changes"]
    assert (save.width, save.height, save.x, save.y) == (400, 150, 440, 437)
    assert save.wid == "0xa00003"
    assert save.wm_class == "Virtuoso Virtuoso"      # collapsed, not doubled
    assert save.is_virtuoso


def test_an_xterm_is_not_mistaken_for_virtuoso() -> None:
    term = next(w for w in windows() if w.title == "AGENT_PX")
    assert not term.is_virtuoso


def test_negative_coordinates_survive_parsing() -> None:
    """Windows can sit off the top-left; a sign error would misplace a click."""
    off = [w for w in windows() if w.x < 0]
    assert off and off[0].x == -8 and off[0].y == -8


def test_wmctrl_is_parsed_too() -> None:
    ws = parse_wmctrl(
        "0x0400009  0 0    624  1280 400  edabox icfb - Log: /home/u/CDS.log\n"
        "0x00a00003  0 440  437  400  150  edabox Save Changes\n"
    )
    assert [w.title for w in ws] == ["icfb - Log: /home/u/CDS.log", "Save Changes"]
    assert (ws[1].width, ws[1].height, ws[1].x, ws[1].y) == (400, 150, 440, 437)


@pytest.mark.parametrize("junk", ["", "   ", "not a window line", "xwininfo: bad"])
def test_junk_lines_are_ignored(junk: str) -> None:
    assert parse_xwininfo(junk) == []
    assert parse_wmctrl(junk) == []


# ------------------------------------------------------- what is a dialog
def test_the_window_manager_scatter_is_not_reported_as_dialogs() -> None:
    """1x1 unnamed input sinks and drag proxies are not forms.

    Reporting them buries the dialog that is actually blocking, which is the
    only thing anyone called this to find out.
    """
    found = find_dialogs(windows(), SCREEN)
    assert all(d.window.title.strip() for d in found)
    assert all(d.window.width >= 80 and d.window.height >= 40 for d in found)


def test_editors_and_logs_are_not_dialogs() -> None:
    titles = {d.window.title for d in find_dialogs(windows(), SCREEN)}
    assert "Schematic Editor XL Editing: mylib ota schematic" not in titles
    assert "icfb - Log: /home/u/CDS.log" not in titles
    assert titles == {"Save Changes", "Error"}


def test_a_dialog_is_found_by_title_even_when_it_is_large() -> None:
    big = Window("0x1", "Library Manager", 900, 700, 10, 10, "Virtuoso")
    assert big.looks_like_a_dialog(SCREEN)


def test_without_a_screen_size_it_falls_back_to_absolute_limits() -> None:
    small = Window("0x1", "Untitled form", 400, 150, 10, 10)
    assert small.looks_like_a_dialog(None)
    assert not Window("0x2", "Untitled form", 1000, 800, 0, 0).looks_like_a_dialog(None)


# ---------------------------------------------- the part that must not slip
@pytest.mark.parametrize("title", [
    "Save Changes", "Save Cellview?", "Delete Cellview", "Replace Existing",
    "Overwrite file?", "Discard Edits", "Quit Virtuoso", "Exit",
    "Close Without Saving", "Unsaved changes", "Check In", "Revert to saved",
])
def test_dialogs_that_change_the_designers_work_are_marked(title: str) -> None:
    assert classify(Window("0x1", title, 400, 150, 0, 0)).destructive


@pytest.mark.parametrize("title", ["Error", "Warning", "Information", "Notice"])
def test_ordinary_notices_are_not_marked_destructive(title: str) -> None:
    assert not classify(Window("0x1", title, 360, 140, 0, 0)).destructive


@pytest.mark.parametrize("button", [
    "OK", "Cancel", "Yes", "No", "Apply", "Save", "Close", "Delete", "Discard",
])
def test_nothing_is_pressed_automatically_on_a_destructive_dialog(button) -> None:
    """The property this whole module exists to guarantee.

    "Save changes before closing?" has no safe automatic answer. Cancel
    discards the work as surely as No does, so neither direction is the
    agent's to choose. It reports and stops.
    """
    allowed, why = button_safety(button, destructive=True)
    assert not allowed
    assert "designer" in why


@pytest.mark.parametrize("button", ["Cancel", "Close", "No", "Dismiss", "abort"])
def test_aborting_an_ordinary_notice_is_allowed(button: str) -> None:
    allowed, _ = button_safety(button, destructive=False)
    assert allowed


@pytest.mark.parametrize("button", ["OK", "Yes", "Apply", "Continue", "Proceed"])
def test_committing_is_never_automatic_even_on_an_ordinary_dialog(button) -> None:
    allowed, why = button_safety(button, destructive=False)
    assert not allowed
    assert "designer" in why


@pytest.mark.parametrize("button", ["", "   ", "Frobnicate", "Button 3"])
def test_an_unrecognised_button_is_refused_rather_than_guessed(button) -> None:
    allowed, _ = button_safety(button, destructive=False)
    assert not allowed


def test_button_names_are_matched_regardless_of_case_or_spacing() -> None:
    assert button_safety("  CANCEL  ", destructive=False)[0]
    assert button_safety("no", destructive=False)[0]


# --------------------------------------------------------------- reporting
def test_the_summary_does_not_claim_to_know_which_one_is_blocking() -> None:
    """Modality is not visible from outside, so it must not be asserted."""
    text = summarise(find_dialogs(windows(), SCREEN))
    assert "most likely blocker" not in text
    assert "Save Changes" in text and "Error" in text


def test_a_single_destructive_dialog_is_called_out() -> None:
    one = find_dialogs([Window("0x1", "Save Changes", 400, 150, 0, 0)], SCREEN)
    text = summarise(one)
    assert "one dialog is open" in text and "designer" in text


def test_one_destructive_among_several_is_named() -> None:
    ws = [Window("0x1", "Error", 360, 140, 0, 0),
          Window("0x2", "Save Changes", 400, 150, 0, 0)]
    text = summarise(find_dialogs(ws, SCREEN))
    assert "One of them, 'Save Changes'" in text


def test_many_dialogs_are_summarised_without_a_wall_of_titles() -> None:
    ws = [Window(f"0x{i}", f"Error {i}", 360, 140, 0, 0) for i in range(9)]
    text = summarise(find_dialogs(ws, SCREEN))
    assert "9 dialogs are open" in text and "and 5 more" in text


def test_no_dialogs_says_so_plainly() -> None:
    assert summarise([]) == "no dialog found on the remote desktop"


def test_geometry_is_reported_for_a_deliberate_click() -> None:
    """Exact coordinates are the point: a click lands where it was aimed."""
    d = find_dialogs(windows(), SCREEN)[0].as_dict()
    assert d["geometry"].count("+") == 2 and "x" in d["geometry"]
    assert d["id"].startswith("0x")


# ------------------------------------------- the wiring, actually executed
# The parsers above are pure and were well covered, and that is exactly how
# six attribute bugs shipped: the tool wrappers read `.status` and `.stderr`
# off a ShellResult, which has neither. Nothing executed those lines until a
# real session would have, by which point it is an AttributeError in front of
# a user. These tests run the wrapper.
import dataclasses  # noqa: E402

from bifrost_mcp.session import Session  # noqa: E402
from bifrost_mcp.shell import ShellResult  # noqa: E402


def test_shell_results_expose_what_the_callers_read() -> None:
    """stderr is merged into stdout by `2>&1`; the status field is exit_code."""
    names = {f.name for f in dataclasses.fields(ShellResult)}
    assert "exit_code" in names and "stdout" in names
    assert "status" not in names and "stderr" not in names


class _Screen:
    size = (1280, 1024)


class _Link:
    def capture(self):
        return _Screen()


class _Shell:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def run(self, command, **kwargs):
        self.calls.append(command)
        return self.result


def _session(stdout: str, exit_code: int = 0) -> Session:
    sess = Session.__new__(Session)        # no VNC connection needed
    sess.link = _Link()
    sess.shell = _Shell(ShellResult(
        command="xwininfo -root -tree", exit_code=exit_code, stdout=stdout))
    return sess


def test_the_dialog_probe_runs_end_to_end() -> None:
    sess = _session(XWININFO)
    out = sess.find_dialogs()
    assert out["available"] is True
    assert out["read_with"] == "xwininfo"
    assert {d["title"] for d in out["dialogs"]} == {"Save Changes", "Error"}
    assert sess.shell.calls == ["xwininfo -root -tree"]


def test_a_missing_xwininfo_is_reported_not_raised() -> None:
    sess = _session("xwininfo: command not found", exit_code=127)
    out = sess.find_dialogs()
    assert out["available"] is False
    assert "xwininfo" in out["note"]
    assert out["dialogs"] == []


def test_a_desktop_with_no_dialogs_says_so() -> None:
    clean = ('  Root window id: 0x1a3 (the root window) "X"\n'
             '     0xb00002 "Schematic Editor XL Editing: mylib ota schematic":'
             ' ("Virtuoso" "Virtuoso")  1000x800+40+40  +40+40\n')
    out = _session(clean).find_dialogs()
    assert out["available"] and out["dialogs"] == []
    assert "no dialog" in out["summary"]
