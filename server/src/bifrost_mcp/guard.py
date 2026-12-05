"""Safety rails: stop flag, rate limiting, dry-run and the write allowlist.

These are intentionally boring and centralised.  Every path that can change
state on the EDA box goes through :class:`Guard` so that a single ``stop`` call
reliably halts an agent that has started doing something unwanted.
"""

from __future__ import annotations

import threading
import time
from collections import deque

from .config import Config
from .errors import PolicyViolation, RateLimited, StoppedByUser
from .pdk import PdkBoundary


class Guard:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        #: The PDK boundary. It lives here because every component that can
        #: read from the machine already holds a Guard, so a read path added
        #: later inherits the boundary instead of having to remember it.
        self.pdk = PdkBoundary(cfg)
        self._lock = threading.Lock()
        self._stopped = False
        self._stop_reason = ""
        self._events: deque[float] = deque()

    # -- emergency stop ---------------------------------------------------
    def stop(self, reason: str = "stopped by user") -> None:
        with self._lock:
            self._stopped = True
            self._stop_reason = reason

    def resume(self) -> None:
        with self._lock:
            self._stopped = False
            self._stop_reason = ""

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def check_stop(self) -> None:
        """Raise if the stop flag is set.  Called between keystroke chunks."""
        with self._lock:
            if self._stopped:
                raise StoppedByUser(self._stop_reason)

    # -- rate limiting ----------------------------------------------------
    def charge(self, cost: int = 1) -> None:
        """Account for *cost* desktop actions, raising once the budget is spent.

        Charged only for what touches the shared VNC desktop: typing runs,
        key presses and clicks. Its one job is to stop a runaway loop from
        hammering a desktop the designer is also using; SSH and the shared
        filesystem are not charged, because they do not touch it and a limit
        there would only slow legitimate work. safety.actions_per_minute = 0
        turns it off. The stop flag is checked either way.
        """
        self.check_stop()
        limit = int(self.cfg.safety.actions_per_minute)
        if limit <= 0:
            return
        now = time.monotonic()
        with self._lock:
            while self._events and now - self._events[0] > 60.0:
                self._events.popleft()
            if len(self._events) + cost > limit:
                raise RateLimited(
                    f"{len(self._events)} actions in the last minute, limit is {limit}"
                )
            for _ in range(cost):
                self._events.append(now)

    # -- content policy ---------------------------------------------------
    def vet_text(self, text: str) -> None:
        """Refuse to type anything on the forbidden list.

        This is a backstop, not a security boundary: it exists so that an agent
        improvising SKILL cannot casually type a delete into a production
        library.  Real protection comes from the allowlist in agent.il and from
        the account's own filesystem permissions.
        """
        low = text.lower()
        for bad in self.cfg.safety.forbidden_substrings:
            if bad and bad.lower() in low:
                raise PolicyViolation(
                    f"refusing to type text containing {bad!r}; "
                    "edit safety.forbidden_substrings if this is a false positive"
                )

    def vet_write_lib(self, lib: str) -> None:
        allowed = self.cfg.safety.write_libs
        if lib not in allowed:
            raise PolicyViolation(
                f"library {lib!r} is not in the write allowlist {allowed}; "
                "add it to safety.write_libs only if it is genuinely a scratch library"
            )

    def vet_confirm(self, confirm: bool, what: str) -> None:
        if self.cfg.safety.confirm_writes and not confirm:
            raise PolicyViolation(
                f"{what} changes design data and safety.confirm_writes is on; "
                "re-issue with confirm=true once you have told the user what will change"
            )

    @property
    def dry_run(self) -> bool:
        return bool(self.cfg.safety.dry_run)
