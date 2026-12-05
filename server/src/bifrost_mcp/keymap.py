"""Mapping from ordinary text to vncdotool key names.

vncdotool's ``_decodeKey`` does two things that matter here:

* a *single character* string is sent as ``KEYMAP.get(k) or ord(k)``.  There are
  no single-character entries in its KEYMAP, so every printable ASCII character
  is sent as its own code point.  X11 keysyms for ASCII are equal to the ASCII
  code point, so ``( ) - = / " ' \\`` and friends all survive unharmed.
* a *multi character* string is split on ``-`` and treated as a chord
  (``"ctrl-c"``).  That means whitespace and control keys have to be referred to
  by name, and a literal ``-`` must be sent as a one-character string.

Everything outside printable ASCII is rejected rather than silently mangled: a
keysym that the remote X server has no keycode for is dropped on the floor, and
a silently dropped character in a SKILL expression is how you end up setting a
transistor width to the wrong value.
"""

from __future__ import annotations

from typing import Iterator

#: Characters that must be sent by name rather than by code point.
NAMED: dict[str, str] = {
    " ": "space",
    "\n": "return",
    "\r": "return",
    "\t": "tab",
}

#: Chord names understood by vncdotool that we expose through ``vnc_key``.
KNOWN_CHORD_PARTS = frozenset(
    {
        "ctrl", "shift", "alt", "meta", "super", "hyper",
        "return", "enter", "space", "tab", "esc", "escape", "bsp", "backspace",
        "del", "delete", "home", "end", "pgup", "pgdn", "ins", "insert",
        "up", "down", "left", "right",
        *(f"f{i}" for i in range(1, 21)),
    }
)

#: Modifier keysyms we force up after any interrupted typing run.
MODIFIERS = ("shift", "ctrl", "alt", "meta", "super")


class UnsendableText(ValueError):
    """Raised when text contains something we refuse to type blind."""


def check_text(text: str) -> None:
    """Reject anything we cannot send losslessly.

    Allowed: printable ASCII (0x20..0x7E), newline and tab.
    """
    for i, ch in enumerate(text):
        o = ord(ch)
        if ch in ("\n", "\r", "\t"):
            continue
        if 0x20 <= o <= 0x7E:
            continue
        raise UnsendableText(
            f"character {ch!r} (U+{o:04X}) at offset {i} cannot be typed over RFB; "
            "only printable ASCII, newline and tab are supported"
        )


def keys_for(text: str) -> Iterator[str]:
    """Yield one vncdotool key name per character of *text*."""
    check_text(text)
    for ch in text:
        yield NAMED.get(ch, ch)


def normalise_chord(combo: str) -> str:
    """Validate a chord such as ``ctrl-c`` and return it unchanged.

    A single character is always legal (it is sent as a code point).  Anything
    longer is split on ``-`` and every part must be a name vncdotool knows,
    otherwise the chord silently turns into a stream of literal characters.
    """
    if len(combo) == 1:
        check_text(combo)
        return combo
    parts = combo.split("-")
    for part in parts:
        if len(part) == 1:
            check_text(part)
            continue
        if part.lower() not in KNOWN_CHORD_PARTS:
            raise UnsendableText(
                f"{part!r} in chord {combo!r} is not a key name vncdotool recognises; "
                f"known names include {sorted(KNOWN_CHORD_PARTS)[:12]}..."
            )
    return combo
