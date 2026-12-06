"""The journal: written before record() returns, synced to the disk in the background."""

from __future__ import annotations

import threading
import time

from bifrost_mcp import journal as journal_mod
from bifrost_mcp.journal import Journal


def test_a_record_is_in_the_file_at_once_and_reaches_the_disk_soon(tmp_path, monkeypatch):
    synced = threading.Event()
    real = journal_mod.os.fsync

    def fsync(fd):
        real(fd)
        synced.set()

    monkeypatch.setattr(journal_mod.os, "fsync", fsync)
    j = Journal(tmp_path / "deep" / "j.jsonl")
    j.record("skill", token="ab12", expr="plus(1 1)")
    assert '"kind": "skill"' in j.tail()[-1]
    assert synced.wait(5)


def test_a_slow_disk_does_not_hold_up_the_calls(tmp_path, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(journal_mod.os, "fsync", lambda fd: gate.wait(5))
    j = Journal(tmp_path / "j.jsonl")
    started = time.monotonic()
    for i in range(5):
        j.record("skill", n=i)
    assert time.monotonic() - started < 1.0
    assert len(j.tail()) == 5
    gate.set()


def test_sync_covers_what_was_written_and_survives_a_missing_file(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(journal_mod.os, "fsync", calls.append)
    j = Journal(tmp_path / "j.jsonl")
    j.sync()                    # nothing written yet: no file, no error
    assert calls == []
    j.record("a")
    j.sync()
    assert calls
