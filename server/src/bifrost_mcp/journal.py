"""Append-only local journal of everything the server did.

The SKILL layer keeps its own replayable journal on the EDA box
(``~/.bifrost/actions.log``).  This one lives on the laptop and records the whole
conversation -- including the reads -- so a session can be audited afterwards
without needing the remote machine.
"""

from __future__ import annotations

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
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                # Never let journalling break the session.
                pass

    def tail(self, n: int = 50) -> list[str]:
        try:
            with self.path.open(encoding="utf-8") as fh:
                return fh.read().splitlines()[-n:]
        except OSError:
            return []
