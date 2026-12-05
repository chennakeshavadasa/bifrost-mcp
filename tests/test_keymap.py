"""Typing: what we are willing to send, and what we refuse to send blind."""

from __future__ import annotations

import pytest

from bifrost_mcp import keymap
from bifrost_mcp.keymap import UnsendableText


@pytest.mark.parametrize("ch", list("()[]{}<>-=+_/\\\"'`~!@#$%^&*|;:,.?"))
def test_every_ascii_symbol_is_sent_as_itself(ch: str) -> None:
    """vncdotool maps a one-character key to ord(), and ASCII == X keysym."""
    assert list(keymap.keys_for(ch)) == [ch]


def test_whitespace_goes_by_name() -> None:
    assert list(keymap.keys_for(" \n\t")) == ["space", "return", "tab"]


def test_a_hyphen_alone_is_literal_not_a_chord() -> None:
    # A multi-character key is split on '-', so a bare hyphen has to stay a
    # single-character key or it would turn into a chord.
    assert list(keymap.keys_for("-")) == ["-"]
    assert list(keymap.keys_for("a-b")) == ["a", "-", "b"]


@pytest.mark.parametrize("text", ["µ", "–", "“quoted”", "naïve", "\x00", "\x1b", "日本"])
def test_non_ascii_is_refused_rather_than_mangled(text: str) -> None:
    """A keysym the remote X server cannot map is dropped silently.

    A silently dropped character inside a SKILL expression is how a transistor
    ends up the wrong width, so this refuses instead.
    """
    with pytest.raises(UnsendableText):
        keymap.check_text(text)


def test_the_offending_character_is_named() -> None:
    with pytest.raises(UnsendableText, match=r"U\+2013"):
        keymap.check_text("a – b")


@pytest.mark.parametrize("combo", ["ctrl-c", "shift-tab", "alt-f4", "a", "esc", "f12"])
def test_valid_chords_pass(combo: str) -> None:
    assert keymap.normalise_chord(combo) == combo


@pytest.mark.parametrize("combo", ["ctrl-contrl", "hyper-blah", "command-q"])
def test_a_misspelt_chord_is_refused(combo: str) -> None:
    # Otherwise vncdotool quietly types the words out as literal characters.
    with pytest.raises(UnsendableText):
        keymap.normalise_chord(combo)


def test_a_long_skill_expression_is_sendable() -> None:
    expr = 'ag_rq("ab12" 1878 24334 "ag_setParam(\\"lib\\" \\"cell\\" \\"M1\\" \\"w\\" \\"1.2u\\")")'
    keys = list(keymap.keys_for(expr))
    assert len(keys) == len(expr)
    assert "space" in keys and '"' in keys and "\\" in keys
