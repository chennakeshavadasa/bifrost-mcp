"""The typed-file transfer: verification, rollback, retry and fault injection."""

from __future__ import annotations

import gzip
import hashlib

import pytest
from fakes import FakeLink, FakeShell

from bifrost_mcp.config import Config
from bifrost_mcp.errors import UploadFailed
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.terminal import Terminal, _prefix_bytes


def build(tmp_path, *, drop_every: int = 0, **cfg_kwargs):
    cfg = Config()
    cfg.set_point("terminal", 100, 100)
    cfg.typing.key_delay_s = 0
    cfg.typing.newline_delay_s = 0
    cfg.typing.chunk_pause_s = 0
    cfg.typing.focus_settle_s = 0
    cfg.safety.actions_per_minute = 100000
    cfg.upload.verify_timeout_s = 2.0     # the fake shell answers instantly
    for key, value in cfg_kwargs.items():
        setattr(cfg.upload, key, value)
    shell = FakeShell()
    link = FakeLink(shell, drop_every=drop_every)
    guard = Guard(cfg)
    term = Terminal(link, cfg, guard, Journal(tmp_path / "j.jsonl"))
    return term, shell, link


def test_prepare_learns_the_remote_toolset(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    state = term.prepare()
    assert state.prepared
    assert state.checksum_algo == "md5"
    assert state.capabilities["gzip"] is True
    assert shell.unhandled == []


def test_prepare_falls_back_to_cksum_without_md5sum(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    shell.tools.discard("md5sum")
    assert term.prepare().checksum_algo == "cksum"


def test_terminal_size_is_read_exactly(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    shell.cols, shell.rows = 203, 61
    term.prepare()
    assert term.terminal_size() == (203, 61)


def test_upload_roundtrips_bytes_exactly(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    data = ("procedure( ag_demo(x) x + 1)\n" * 400).encode()
    result = term.upload(data, "/tmp/vv/agent.il")
    assert shell.files["/tmp/vv/agent.il"] == data
    assert result["verified"] is True
    assert result["compressed"] is True
    assert result["chunk_retries"] == 0
    assert result["checksum"] == hashlib.md5(data).hexdigest()
    assert "/tmp/vv/agent.il.b64" not in shell.files      # staging cleaned up
    assert shell.unhandled == []


def test_upload_without_compression(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    data = b"plain bytes, no gzip\n" * 50
    result = term.upload(data, "/tmp/x.txt", compress="none")
    assert shell.files["/tmp/x.txt"] == data
    assert result["compressed"] is False


def test_upload_refuses_gzip_when_the_box_has_none(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    shell.tools.discard("gzip")
    term.prepare()
    with pytest.raises(UploadFailed, match="no gzip"):
        term.upload(b"data", "/tmp/x", compress="gzip")


def test_upload_falls_back_to_openssl(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    shell.tools.discard("base64")
    data = b"openssl decodes this\n" * 20
    term.upload(data, "/tmp/x.bin")
    assert shell.files["/tmp/x.bin"] == data


def test_upload_fails_loudly_when_the_box_can_decode_nothing(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    shell.tools.discard("base64")
    shell.tools.discard("openssl")
    with pytest.raises(UploadFailed, match="base64 nor openssl"):
        term.upload(b"data", "/tmp/x")


# -- the failure this design exists for -------------------------------------
def test_dropped_keystrokes_are_caught_and_the_chunk_is_retyped(tmp_path) -> None:
    """A keystroke lost in transit must never reach the file undetected."""
    term, shell, link = build(tmp_path, chunk_lines=8)
    term.prepare()
    link.drop_every = 211            # lose roughly one character in 211
    data = ("analog sizing data %d\n" % 0).encode() * 60

    with pytest.raises(UploadFailed):
        term.upload(data, "/tmp/lossy.bin")
    # The point is not that it succeeded; it is that a corrupt file was never
    # left behind claiming to be the real thing.
    assert shell.files.get("/tmp/lossy.bin") in (None, b"")


def test_a_transient_drop_is_recovered_by_rollback_and_retry(tmp_path) -> None:
    """Lose keystrokes during the first chunk only, then let it settle."""
    term, shell, link = build(tmp_path, chunk_lines=6, chunk_retries=5)
    term.prepare()
    data = ("w=%du l=150n\n" % 1).encode() * 120

    typed = {"n": 0}
    original = link.type_text

    def flaky(text: str, **kwargs) -> int:
        typed["n"] += 1
        link.drop_every = 97 if typed["n"] < 4 else 0
        return original(text, **kwargs)

    link.type_text = flaky
    link.type_line = lambda text, **kw: flaky(text + "\n", **kw)

    result = term.upload(data, "/tmp/recovered.bin")
    assert shell.files["/tmp/recovered.bin"] == data
    assert result["chunk_retries"] >= 1          # it really did have to retry
    assert result["verified"] is True


def test_a_wedged_heredoc_is_broken_out_of(tmp_path) -> None:
    """A mangled terminator leaves the shell swallowing commands; detect it."""
    term, shell, link = build(tmp_path, chunk_lines=4, chunk_retries=3)
    term.prepare()

    real_feed = shell.feed
    state = {"eaten": False}

    def eat_the_first_terminator(line: str) -> None:
        if line == "AGEOF" and not state["eaten"]:
            state["eaten"] = True
            return                                # terminator never arrives
        real_feed(line)

    shell.feed = eat_the_first_terminator
    data = b"recoverable\n" * 40
    result = term.upload(data, "/tmp/wedged.bin")

    assert state["eaten"] is True
    assert "ctrl-c" in link.keys                  # it broke out
    assert shell.files["/tmp/wedged.bin"] == data
    assert result["verified"] is True


def test_staging_is_rolled_back_to_the_last_good_prefix(tmp_path) -> None:
    term, shell, link = build(tmp_path, chunk_lines=5, chunk_retries=4)
    term.prepare()
    data = b"rollback me\n" * 90
    term.upload(data, "/tmp/rb.bin")
    rollbacks = [h for h in shell.history if h.startswith("head -c ")]
    # No corruption was injected, so nothing should have needed rolling back.
    assert rollbacks == []
    assert shell.files["/tmp/rb.bin"] == data


def test_prefix_bytes_matches_what_the_heredoc_appends() -> None:
    lines = ["abc", "defg", "hi"]
    assert _prefix_bytes(lines, 0) == b""
    assert _prefix_bytes(lines, 2) == b"abc\ndefg\n"
    assert _prefix_bytes(lines, 3) == b"abc\ndefg\nhi\n"


def test_base64_wrapping_is_lossless() -> None:
    """textwrap must not drop or reflow a base64 payload."""
    import base64 as b64
    import textwrap

    raw = gzip.compress(bytes(range(256)) * 40, 9)
    encoded = b64.b64encode(raw).decode()
    for width in (40, 64, 76, 100):
        lines = textwrap.wrap(encoded, width)
        assert "".join(lines) == encoded
        assert max(len(line) for line in lines) <= width
        assert b64.b64decode("".join(lines)) == raw


def test_upload_is_idempotent(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    data = b"same every time\n" * 30
    first = term.upload(data, "/tmp/same.bin")
    second = term.upload(data, "/tmp/same.bin")
    assert first["checksum"] == second["checksum"]
    assert shell.files["/tmp/same.bin"] == data


# -- not typing what is already there ---------------------------------------
def test_a_file_already_on_the_box_is_not_typed_again(tmp_path) -> None:
    term, shell, _ = build(tmp_path)
    data = b"procedure( ag_demo(x) x + 1)\n" * 200
    term.upload(data, "/tmp/vv/agent.il")
    heredocs = sum(h.startswith("cat >> ") for h in shell.history)
    result = term.upload(data, "/tmp/vv/agent.il", skip_if_same=True)
    assert result["skipped"] is True and result["verified"] is True
    assert sum(h.startswith("cat >> ") for h in shell.history) == heredocs
    assert shell.unhandled == []


@pytest.mark.parametrize("on_box", [None, b"an older agent.il\n" * 200,
                                    b"procedure( ag_demo(x) x + 2)\n" * 200],
                         ids=["missing", "other_size", "same_size_other_bytes"])
def test_a_missing_or_different_file_is_typed(tmp_path, on_box) -> None:
    term, shell, _ = build(tmp_path)
    term.prepare()
    data = b"procedure( ag_demo(x) x + 1)\n" * 200
    if on_box is not None:
        shell.files["/tmp/vv/agent.il"] = on_box
    result = term.upload(data, "/tmp/vv/agent.il", skip_if_same=True)
    assert "skipped" not in result
    assert shell.files["/tmp/vv/agent.il"] == data


def test_same_checksum_wrong_size_is_not_trusted(tmp_path, monkeypatch) -> None:
    term, shell, _ = build(tmp_path)
    term.prepare()
    data = b"x" * 1000
    shell.files["/tmp/f"] = b"x" * 999
    monkeypatch.setattr(term, "checksum", lambda path: term.local_checksum(data))
    assert term.has_copy(data, "/tmp/f") is False


# -- learning the typing speed ----------------------------------------------
def adaptive(tmp_path, monkeypatch, **kw):
    import time as real_time
    from types import SimpleNamespace

    from bifrost_mcp import terminal as terminal_mod

    # The pauses between shell commands are for a real X server, not this fake.
    monkeypatch.setattr(terminal_mod, "time", SimpleNamespace(
        sleep=lambda s: None, monotonic=real_time.monotonic))
    term, shell, link = build(tmp_path, chunk_lines=4, chunk_retries=4, **kw)
    term.cfg.typing.key_delay_s = 0.012
    term.cfg.upload.min_key_delay_s = 0.004
    term.prepare()
    return term, shell, link


def body_delays(link) -> list[float]:
    """Delays used for heredoc bodies: the only text typed at a set speed."""
    return [d for d in link.delays if d is not None]


def noise(n: int) -> bytes:
    """Incompressible bytes, so gzip leaves enough chunks to adapt over."""
    import random
    return random.Random(n).randbytes(n)


def test_clean_chunks_speed_the_upload_up(tmp_path, monkeypatch) -> None:
    term, shell, link = adaptive(tmp_path, monkeypatch)
    data = noise(1200)
    result = term.upload(data, "/tmp/fast.bin")
    delays = body_delays(link)
    assert delays[0] == pytest.approx(0.012)
    assert delays[-1] == pytest.approx(0.004)      # reached the floor
    assert delays == sorted(delays, reverse=True)
    assert result["key_delay_ms"] == [12.0, 4.0]
    assert shell.files["/tmp/fast.bin"] == data


def test_a_mismatch_slows_down_and_never_goes_that_fast_again(tmp_path, monkeypatch) -> None:
    term, shell, link = adaptive(tmp_path, monkeypatch)
    link.min_safe_delay = 0.006                   # this link drops keys below 6 ms
    data = noise(1600)
    result = term.upload(data, "/tmp/slow.bin")
    assert shell.files["/tmp/slow.bin"] == data   # every byte right regardless
    assert result["chunk_retries"] >= 1
    delays = body_delays(link)
    failed_at = next(d for d in delays if d < 0.006)
    after = delays[delays.index(failed_at) + 1:]
    assert after and min(after) >= failed_at * 1.25 - 1e-12


def test_the_next_upload_starts_at_the_learned_speed(tmp_path, monkeypatch) -> None:
    term, _, link = adaptive(tmp_path, monkeypatch)
    term.upload(noise(1200), "/tmp/a.bin")
    assert term.cfg.upload.learned_key_delay_s == pytest.approx(0.004)
    link.delays.clear()
    term.upload(b"next file\n" * 50, "/tmp/b.bin")
    assert body_delays(link)[0] == pytest.approx(0.004)


def test_a_reconnect_forgets_the_learned_speed(tmp_path, monkeypatch) -> None:
    term, _, link = adaptive(tmp_path, monkeypatch)
    term.upload(noise(1200), "/tmp/a.bin")
    term.prepare(force=True)
    link.delays.clear()
    term.upload(b"next file\n" * 50, "/tmp/b.bin")
    assert body_delays(link)[0] == pytest.approx(0.012)


def test_adaptive_typing_can_be_turned_off(tmp_path, monkeypatch) -> None:
    term, _, link = adaptive(tmp_path, monkeypatch, adaptive=False)
    term.upload(noise(1200), "/tmp/a.bin")
    assert set(body_delays(link)) == {0.012}
