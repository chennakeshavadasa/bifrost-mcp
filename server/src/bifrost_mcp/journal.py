"""Append-only local journal of everything the server did.

The SKILL layer keeps its own replayable journal on the EDA box
(``~/.bifrost/actions.log``).  This one lives on the laptop and records the whole
conversation -- including the reads -- so a session can be audited afterwards
without needing the remote machine.

A record is written to the file before record() returns, so it can be read
back at once and a crash of this program loses nothing. It is synced to the
disk a moment later, by a background thread, so a call does not wait for the
disk: every SKILL call writes two records, and syncing each before returning
cost about a millisecond, more than the call itself took. Only a power cut or
an operating-system crash in that moment can lose the last records.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .config import default_config_path


class Journal:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else default_config_path().parent / "session.jsonl"
        self._lock = threading.Lock()
        self._unsynced = threading.Event()
        self._syncer: threading.Thread | None = None

    def record(self, kind: str, **fields: Any) -> None:
        entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind}
        for key, value in fields.items():
            if isinstance(value, (bytes, bytearray)):
                value = f"<{len(value)} bytes>"
            elif isinstance(value, str) and len(value) > 4000:
                value = value[:4000] + f"...<truncated {len(value) - 4000}>"
            entry[key] = value
        line = json.dumps(entry, default=str, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                # Never let journalling break the session.
                return
            self._unsynced.set()
            if self._syncer is None:
                self._syncer = threading.Thread(target=self._sync_loop,
                                                name="journal-sync", daemon=True)
                self._syncer.start()
                atexit.register(self.sync)

    def sync(self) -> None:
        """Put every record written so far on the disk."""
        self._unsynced.clear()
        try:
            # Opened for writing: Windows syncs only a handle that may write.
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _sync_loop(self) -> None:
        # The flag is cleared before each sync starts, so a record written
        # during a sync is covered by the next one.
        while True:
            self._unsynced.wait()
            self.sync()

    def tail(self, n: int = 50) -> list[str]:
        try:
            with self.path.open(encoding="utf-8") as fh:
                return fh.read().splitlines()[-n:]
        except OSError:
            return []
