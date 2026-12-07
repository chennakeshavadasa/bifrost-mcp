"""The CIW protocol: call construction, checksums, parsing and pagination."""

from __future__ import annotations

import zlib

import pytest
from fake_ciw import AG_RQ, FakePixelChannel, FakeVirtuoso, unescape_skill_string
from fakes import FakeLink, FakeShell

from bifrost_mcp.ciw import Ciw, SkillApi, UnsafeName, adler_pair, safe_name, skill_string
from bifrost_mcp.config import Config
from bifrost_mcp.errors import (
    PolicyViolation,
    SkillError,
    SkillTimeout,
    VVError,
)
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal


def build(tmp_path, **safety):
    cfg = Config()
    cfg.set_point("ciw_input", 500, 900)
    cfg.typing.key_delay_s = 0
    cfg.typing.newline_delay_s = 0
    cfg.typing.chunk_pause_s = 0
    cfg.typing.focus_settle_s = 0
    cfg.safety.actions_per_minute = 100000
    for key, value in safety.items():
        setattr(cfg.safety, key, value)
    virtuoso = FakeVirtuoso()
    shell = FakeShell()
    link = FakeLink(shell)
    link.type_text = _tee(link, virtuoso)
    guard = Guard(cfg)
    ciw = Ciw(link, cfg, guard, Journal(tmp_path / "j.jsonl"), FakePixelChannel(virtuoso))
    return ciw, virtuoso, guard, cfg


def _tee(link: FakeLink, virtuoso: FakeVirtuoso):
    """Route typed lines into the fake Virtuoso instead of the fake shell."""
    buffer = {"text": ""}

    def type_text(text: str, **kwargs) -> int:
        for ch in text:
            if ch == "\n":
                virtuoso.feed(buffer["text"])
                buffer["text"] = ""
            else:
                buffer["text"] += ch
        return len(text)

    link.type_line = lambda text, **kw: type_text(text + "\n", **kw)
    return type_text


# -- expression construction ------------------------------------------------
def test_skill_string_escapes_quotes_and_backslashes() -> None:
    assert skill_string('a"b') == '"a\\"b"'
    assert skill_string("a\\b") == '"a\\\\b"'
    assert skill_string("") == '""'


def test_call_is_well_formed_and_checksummed() -> None:
    ciw = Ciw.__new__(Ciw)
    expr = 'ag_getSch("demo_lib" "ota")'
    call = ciw.build_call(expr, "ab12")
    match = AG_RQ.match(call)
    assert match is not None
    assert unescape_skill_string(match.group("expr")) == expr
    assert (int(match.group("a")), int(match.group("b"))) == adler_pair(expr)


def test_adler_pair_matches_zlib() -> None:
    for text in ("", "a", 'ag_cat("/tmp/x.log")', "x" * 5000):
        a, b = adler_pair(text)
        assert (b << 16 | a) == zlib.adler32(text.encode())


def test_multiline_and_oversized_expressions_are_refused() -> None:
    ciw = Ciw.__new__(Ciw)
    with pytest.raises(VVError, match="single line"):
        ciw.build_call("a\nb", "tok")
    with pytest.raises(VVError, match="over the"):
        ciw.build_call("x" * 5000, "tok")
    with pytest.raises(VVError, match="empty"):
        ciw.build_call("   ", "tok")


# -- name safety ------------------------------------------------------------
@pytest.mark.parametrize("name", [
    'lib" dbDeleteObject(x) "', "a b", "../../etc/passwd", "", "x;y",
    'a\\"b', "lib)", "(lib", "-lead",
])
def test_injection_attempts_are_refused(name: str) -> None:
    with pytest.raises(UnsafeName):
        safe_name(name)


@pytest.mark.parametrize("name", ["demo_lib", "ota_2stage", "nmos_lvt",
                                  "lib.v2", "cell$1", "a-b", "_x", "9lives"])
def test_ordinary_names_are_allowed(name: str) -> None:
    assert safe_name(name) == name


# -- the round trip ---------------------------------------------------------
def test_run_round_trips_through_the_protocol(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    result = ciw.run("ag_ping()")
    assert result.ok and result.status == "OK"
    assert result.exact is True
    assert "pong" in result.text
    assert virtuoso.calls == ["ag_ping()"]


def test_header_and_parser_agree_with_agent_il(tmp_path) -> None:
    """The fake writes agent.il's own format string; the parser must read it."""
    ciw, _, _, _ = build(tmp_path)
    result = ciw.run("ag_ping()")
    assert result.page == 1 and result.pages == 1
    assert result.token and len(result.token) == 4


def test_pagination_is_reported_and_fetchable(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    first = ciw.run("ag_listLibs()")
    assert first.pages == 3                 # 96 lines at 40 per page
    assert len(first.lines) == 40
    everything = ciw.read_all_pages(first)
    assert len(everything.lines) == 96
    assert everything.lines[-1] == "lib_094"
    # Read to the end, so nothing says there is more to fetch ...
    assert everything.page == everything.pages == 3
    # ... and a read cut at its limit says where it stopped.
    cut = ciw.read_all_pages(ciw.run("ag_listLibs()"), limit=2)
    assert len(cut.lines) == 80 and (cut.page, cut.pages) == (2, 3)


def test_a_corrupted_expression_is_refused_by_virtuoso(tmp_path) -> None:
    """Flip a character in flight; nothing may be evaluated."""
    ciw, virtuoso, _, _ = build(tmp_path)
    original = ciw.link.type_line

    def corrupt(text: str, **kwargs):
        return original(text.replace("ag_ping", "ag_pong"), **kwargs)

    ciw.link.type_line = corrupt
    with pytest.raises(SkillError, match="corrupted"):
        ciw.run("ag_ping()")
    assert virtuoso.status == "ERRCK"


def test_a_half_written_page_is_not_parsed(tmp_path) -> None:
    """A frame captured mid-write has no footer; wait rather than guess."""
    ciw, virtuoso, _, _ = build(tmp_path)
    virtuoso.corrupt_next = True
    with pytest.raises(VVError):
        ciw.run("ag_ping()", timeout_s=1.0)


def test_a_stale_answer_is_not_mistaken_for_the_new_one(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    ciw.run("ag_ping()")
    virtuoso.busy_calls = 1           # the next call produces no new output
    with pytest.raises(VVError):
        ciw.run("ag_listLibs()", timeout_s=1.0)


# -- the typed wrappers -----------------------------------------------------
def test_wrappers_build_the_expressions_they_claim(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    api = SkillApi(ciw, guard)
    api.get_schematic("demo_lib", "ota", "schematic")
    assert virtuoso.calls[-1] == 'ag_getSch("demo_lib" "ota" "schematic")'
    api.list_cells("demo_lib", "^ota")
    assert virtuoso.calls[-1] == 'ag_listCells("demo_lib" "^ota")'
    api.cat("/tmp/sim.log", 50)
    assert virtuoso.calls[-1] == 'ag_cat("/tmp/sim.log" 50)'


def test_writes_outside_the_allowlist_are_refused(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    api = SkillApi(ciw, guard)
    with pytest.raises(PolicyViolation, match="allowlist"):
        api.set_param("pdk_lib", "ota", "M1", "w", "2u", confirm=True)
    assert virtuoso.calls == []          # nothing was typed at all


def test_writes_need_confirmation(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    api = SkillApi(ciw, guard)
    with pytest.raises(PolicyViolation, match="confirm"):
        api.set_param("agent_scratch", "ota", "M1", "w", "2u")
    assert virtuoso.calls == []
    api.set_param("agent_scratch", "ota", "M1", "w", "2u", confirm=True)
    # The write is followed by an independent re-read, so it is not the last
    # call any more -- that is exactly what the readback is for.
    assert 'ag_setParam("agent_scratch" "ota" "M1" "w" "2u" "schematic")' in virtuoso.calls
    assert virtuoso.calls[-1].startswith("ag_getInst(")


def test_confirmation_can_be_switched_off_deliberately(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path, confirm_writes=False)
    SkillApi(ciw, guard).set_param("agent_scratch", "ota", "M1", "w", "2u")
    assert any(c.startswith("ag_setParam(") for c in virtuoso.calls)


def test_forbidden_text_never_reaches_the_ciw(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    with pytest.raises(PolicyViolation):
        ciw.run('ddDeleteObj(ddGetObj("lib"))')
    assert virtuoso.calls == []


# -- write verification -----------------------------------------------------
def test_a_write_is_read_back_and_confirmed(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    api = SkillApi(ciw, guard)
    result = api.set_param("agent_scratch", "ota", "M1", "w", "2.4u", confirm=True)
    check = result.verification
    assert check is not None and check.status == "verified"
    assert len(check.checks) == 2, "the after-line and an independent re-read"
    assert "re-read" in check.checks[1]["source"]
    assert virtuoso.devices["M1"]["w"] == "2.4u"


def test_a_callback_that_overrides_the_value_is_caught(tmp_path) -> None:
    """The real failure this guards against: the PDK clamps what you asked for.

    ag_setParam would still report 'saved', and without a readback the agent
    would tell the designer the device is 2.4u wide when it is not.
    """
    ciw, virtuoso, guard, _ = build(tmp_path)
    virtuoso.clamp_to = "1.0u"
    result = SkillApi(ciw, guard).set_param(
        "agent_scratch", "ota", "M1", "w", "2.4u", confirm=True
    )
    check = result.verification
    assert check.status == "MISMATCH"
    assert check.readback == "1.0u"
    assert "Do not report this change as made" in check.detail


def test_reformatting_by_the_pdk_is_not_reported_as_a_failure(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    virtuoso.clamp_to = "2.4e-06"
    result = SkillApi(ciw, guard).set_param(
        "agent_scratch", "ota", "M1", "w", "2.4u", confirm=True
    )
    assert result.verification.status == "normalised"
    assert result.verification.ok


def test_a_dry_run_is_not_claimed_to_be_verified(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)

    def dry(expr, **kwargs):
        virtuoso.feed(ciw.build_call(expr, ciw.token()))
        virtuoso._emit(["DRYRUN would set to 2.4u"], "DRYRUN")
        return ciw._read(None, timeout_s=5.0)

    ciw.run = dry
    result = SkillApi(ciw, guard).set_param(
        "agent_scratch", "ota", "M1", "w", "2.4u", confirm=True
    )
    assert result.verification.status == "skipped"
    assert "nothing was written" in result.verification.detail


def test_verification_can_be_switched_off(tmp_path) -> None:
    ciw, virtuoso, guard, _ = build(tmp_path)
    SkillApi(ciw, guard).set_param("agent_scratch", "ota", "M1", "w", "2.4u",
                                   confirm=True, readback=False)
    assert not any(c.startswith("ag_getInst") for c in virtuoso.calls)


def test_a_timeout_says_what_it_saw_on_screen(tmp_path) -> None:
    """A modal dialog looks exactly like a slow machine. Say which it is."""
    ciw, virtuoso, _, cfg = build(tmp_path)
    cfg.set_region("output", 0, 0, 400, 200)      # so the OCR fallback is reachable
    ciw.diagnose = lambda: "a dialog looks to be open (OK, Cancel)"
    virtuoso.busy_calls = 1
    with pytest.raises(SkillTimeout, match="dialog looks to be open"):
        ciw.run("ag_ping()", timeout_s=1.0)
