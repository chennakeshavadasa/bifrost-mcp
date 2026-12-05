"""Open windows and modal forms: find them, say what they are, and be careful.

A modal form is the characteristic way an agent driving Virtuoso dies. It
blocks the CIW completely, and from the far end of a VNC link that looks
exactly like a slow machine: SKILL goes in, nothing comes back, and the agent
retries into a window that is not listening. Minutes go by.

The route out matters as much as the detection. Reading the screen with OCR
and clicking where a button seems to be is guessing twice over -- at what the
dialog says, and at where its buttons are. A dialog that asks whether to save
changes is exactly the kind where guessing wrong destroys a day's work.

So this module works from facts instead:

* **X tells us what windows exist.** ``xwininfo`` and ``wmctrl`` report every
  window's title, class and exact geometry. This works even while the CIW is
  blocked, because Virtuoso's forms are application-modal: the xterm on the
  same desktop keeps running, and the remote shell with it. That is the whole
  reason detection is possible at all when SKILL is not.
* **SKILL tells us what forms Virtuoso thinks it has open**, when SKILL is
  running. Richer, and the right way to dismiss one -- a form cancelled
  through ``hiFormCancel`` is cancelled properly, with no coordinates
  involved.

Nothing here dismisses anything on its own. A dialog is a question somebody's
work depends on; the agent reports it and the designer decides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Buttons that abandon whatever the dialog was asking about. Pressing one
#: loses no work that was not already going to be lost by not answering.
ABORT_BUTTONS = ("cancel", "close", "no", "dismiss", "abort")

#: Buttons that commit. Never pressed without the designer saying so.
COMMIT_BUTTONS = ("ok", "yes", "apply", "save", "replace", "overwrite",
                  "continue", "proceed", "delete", "remove", "discard", "quit")

#: Words in a dialog's title or text that mean it is about to change or lose
#: something. These are never dismissed automatically, in either direction --
#: "Cancel" on a "Save changes before closing?" form discards the work just as
#: surely as "No" does.
DESTRUCTIVE_WORDS = (
    "save", "delete", "remove", "overwrite", "replace", "discard", "purge",
    "quit", "exit", "close without", "lose", "unsaved", "check in", "checkin",
    "revert", "clear",
)

#: Title fragments that mark a window as a dialog rather than an editor.
DIALOG_TITLES = (
    "error", "warning", "confirm", "question", "information", "message",
    "save", "delete", "replace", "overwrite", "abort", "notice", "alert",
    "browser", "options", "properties", "edit object", "library manager",
)

#: WM_CLASS fragments that mean the window belongs to Virtuoso.
VIRTUOSO_CLASSES = ("virtuoso", "cadence", "icfb", "cdsui")

# 0x2600001 "Save Changes": ("Virtuoso" "Virtuoso")  400x150+440+437  +440+437
_XWININFO = re.compile(
    r"^\s*(0x[0-9a-fA-F]+)\s+"
    r'(?:"(?P<title>[^"]*)"|\(has no name\))'
    r'(?:\s*:\s*\((?P<cls>[^)]*)\))?'
    r"\s+(?P<w>\d+)x(?P<h>\d+)\+(?P<gx>-?\d+)\+(?P<gy>-?\d+)"
    r"\s+\+(?P<x>-?\d+)\+(?P<y>-?\d+)"
)

# 0x2600001  0 440  437  400  150  host Save Changes
_WMCTRL = re.compile(
    r"^\s*(0x[0-9a-fA-F]+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(\d+)\s+(\d+)\s+"
    r"(\S+)\s+(?P<title>.*)$"
)


@dataclass
class Window:
    """One X window, as the window manager sees it."""

    wid: str
    title: str
    width: int
    height: int
    x: int
    y: int
    wm_class: str = ""
    source: str = ""

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    @property
    def is_virtuoso(self) -> bool:
        blob = f"{self.wm_class} {self.title}".lower()
        return any(c in blob for c in VIRTUOSO_CLASSES)

    def looks_like_a_dialog(self, screen: tuple[int, int] | None = None) -> bool:
        """Small, or named like a dialog.

        Size alone is not enough -- a Library Manager is small and is not
        modal -- and a title alone is not enough either, because a schematic
        window's title contains the cell name and little else. Either signal
        is treated as enough to *report*; nothing is dismissed on this basis.
        """
        # Window managers scatter tiny unnamed helper windows across the root
        # -- icon holders, drag proxies, 1x1 input sinks. They are not dialogs
        # and reporting them as such buries the one that matters.
        if not self.title.strip():
            return False
        if self.width < 80 or self.height < 40:
            return False
        low = self.title.lower()
        if any(word in low for word in DIALOG_TITLES):
            return True
        if screen and screen[0] > 0 and screen[1] > 0:
            # A quarter of the desktop is generous for a form and still well
            # under a schematic window, which is what we are excluding.
            return (self.area <= 0.25 * screen[0] * screen[1]
                    and self.height < 600)
        return self.width < 700 and self.height < 500

    def as_dict(self) -> dict:
        return {
            "id": self.wid, "title": self.title, "class": self.wm_class,
            "geometry": f"{self.width}x{self.height}+{self.x}+{self.y}",
            "source": self.source,
        }


@dataclass
class Dialog:
    """A window judged to be a dialog, with what we dare do about it."""

    window: Window
    destructive: bool = False
    reason: str = ""
    buttons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = self.window.as_dict()
        d["destructive"] = self.destructive
        d["reason"] = self.reason
        if self.buttons:
            d["buttons"] = self.buttons
        return d


def parse_xwininfo(text: str) -> list[Window]:
    """Parse ``xwininfo -root -tree``.

    Only direct children of the root matter: the tree also lists every button
    and label inside a window, and treating those as windows would produce
    dozens of phantom dialogs.
    """
    windows: list[Window] = []
    for line in (text or "").splitlines():
        if "(the root window)" in line or "Root window id" in line:
            continue
        m = _XWININFO.match(line)
        if not m:
            continue
        title = (m.group("title") or "").strip()
        cls = " ".join((m.group("cls") or "").replace('"', " ").split())
        windows.append(Window(
            wid=m.group(1), title=title,
            width=int(m.group("w")), height=int(m.group("h")),
            x=int(m.group("x")), y=int(m.group("y")),
            wm_class=cls, source="xwininfo",
        ))
    return windows


def parse_wmctrl(text: str) -> list[Window]:
    """Parse ``wmctrl -lG`` (id, desktop, x, y, w, h, host, title)."""
    windows: list[Window] = []
    for line in (text or "").splitlines():
        m = _WMCTRL.match(line)
        if not m:
            continue
        windows.append(Window(
            wid=m.group(1), title=m.group("title").strip(),
            x=int(m.group(3)), y=int(m.group(4)),
            width=int(m.group(5)), height=int(m.group(6)),
            source="wmctrl",
        ))
    return windows


def classify(window: Window) -> Dialog:
    """Decide how dangerous a dialog is to answer blindly."""
    low = f"{window.title}".lower()
    hits = [w for w in DESTRUCTIVE_WORDS if w in low]
    if hits:
        return Dialog(
            window, destructive=True,
            reason=(
                f"its title mentions {', '.join(sorted(set(hits)))}, so both "
                "answers may lose or change work. The designer decides this one."
            ),
        )
    return Dialog(
        window, destructive=False,
        reason="nothing in the title suggests answering it changes anything",
    )


def find_dialogs(windows: list[Window],
                 screen: tuple[int, int] | None = None) -> list[Dialog]:
    """Dialogs among *windows*, most likely to be blocking first."""
    found = [classify(w) for w in windows if w.looks_like_a_dialog(screen)]
    found.sort(key=lambda d: (not d.window.is_virtuoso, d.window.area))
    return found


def button_safety(button: str, *, destructive: bool) -> tuple[bool, str]:
    """May this button be pressed on the agent's own initiative? Usually not.

    Returns (allowed, why). The only automatic press is an abort on a dialog
    whose title gives no sign that aborting changes anything -- an "Error"
    box with a "Close" button, which is the common case and the one worth
    clearing without a round trip to the designer.
    """
    name = (button or "").strip().lower()
    if not name:
        return False, "no button named"
    if destructive:
        return False, (
            "this dialog is about saving, replacing or discarding something. "
            "Both answers change what happens to the designer's work, so it is "
            "theirs to answer. Show them the dialog."
        )
    if name in ABORT_BUTTONS:
        return True, f"{button!r} abandons the dialog without committing anything"
    if name in COMMIT_BUTTONS:
        return False, (
            f"{button!r} commits whatever the dialog was asking about. Ask the "
            "designer, then pass allow_commit=true if they say so."
        )
    return False, (
        f"{button!r} is not a button this tool recognises as safe. Show the "
        "designer the dialog rather than guessing what it does."
    )


def summarise(dialogs: list[Dialog]) -> str:
    """One line for the top of a result, written for someone who stepped away."""
    if not dialogs:
        return "no dialog found on the remote desktop"
    risky = [d for d in dialogs if d.destructive]
    if len(dialogs) == 1:
        one = dialogs[0]
        note = " -- it is about saving or discarding, so ask the designer" \
            if one.destructive else ""
        return f"one dialog is open: {one.window.title!r}{note}"
    # Which one is modal is not visible from outside, so do not claim it.
    titles = ", ".join(repr(d.window.title) for d in dialogs[:4])
    tail = f" and {len(dialogs) - 4} more" if len(dialogs) > 4 else ""
    if not risky:
        warn = ""
    elif len(risky) == 1:
        warn = (
            f" One of them, {risky[0].window.title!r}, asks about saving or "
            "discarding something; that one is the designer's to answer."
        )
    else:
        warn = (
            f" {len(risky)} of them ask about saving or discarding something; "
            "those are the designer's to answer."
        )
    return f"{len(dialogs)} dialogs are open: {titles}{tail}.{warn}"
