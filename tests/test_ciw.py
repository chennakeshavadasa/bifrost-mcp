"""The CIW protocol: call construction, checksums, parsing and pagination."""

from __future__ import annotations

import zlib

import pytest
from fake_ciw import AG_RQ, FakePixelChannel, FakeVirtuoso, unescape_skill_string
from fakes import FakeLink, FakeShell

from bifrost_mcp.ciw import (
    BATCH_SINCE,
    MAX_EXPR_CHARS,
    TYPED_BATCH,
    TYPED_BATCH_CHARS,
    Ciw,
    SkillApi,
    UnsafeName,
    adler_pair,
    agent_version,
    safe_name,
    skill_string,
    split_batch,
)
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


# -- several calls in one typed call (agent.il 1.6.0, ag_rqMany) --------------
def _batching(tmp_path, **safety):
    """A CIW on an agent.il with ag_rqMany, its version learned; typed lines kept."""
    ciw, virtuoso, _, cfg = build(tmp_path, **safety)
    virtuoso.version = "1.6.0"
    assert ciw.run("ag_ping()").agent == "1.6.0" and ciw.agent_version == "1.6.0"
    typed: list[str] = []
    original = ciw.link.type_line
    ciw.link.type_line = lambda text, **kw: (typed.append(text), original(text, **kw))[1]
    virtuoso.calls.clear()
    return ciw, virtuoso, typed, cfg


def _journal(tmp_path) -> list[dict]:
    import json
    return [json.loads(line) for line in (tmp_path / "j.jsonl").read_text().splitlines()]


def test_the_first_call_goes_alone_and_its_answer_says_which_agent_il_is_loaded(tmp_path):
    ciw, virtuoso, _, _ = build(tmp_path)
    virtuoso.version = "1.6.0"
    first, libs, version = ciw.run_many(["ag_ping()", "ag_listLibs()", "ag_version_info()"])
    assert virtuoso.batches == [["ag_listLibs()", "ag_version_info()"]]
    assert first.agent == "1.6.0" and first.source.startswith("pixel")
    assert libs.token.endswith(".1") and version.token == libs.token[:-1] + "2"
    assert libs.source.endswith("batch of 2") and libs.exact and libs.status == "OK"
    assert len(libs.lines) == 96 and libs.lines[0] == "LIBS 95"      # past a page break
    assert version.lines[1] == "AGENT 1.6.0"
    ciw.forget_release()
    assert ciw.agent_version is None


def test_calls_typed_together_go_as_one_line_and_one_read(tmp_path) -> None:
    """One at a time this is 5 typed lines (ag_listLibs alone is 3 pages);
    batched, one line and the two pages the joint answer fills."""
    ciw, virtuoso, typed, _ = _batching(tmp_path)
    ping, libs, version = ciw.run_many(["ag_ping()", "ag_listLibs()", "ag_version_info()"])
    assert typed[0].startswith('ag_rqMany("') and len(typed) == 3
    assert [AG_RQ.match(t).group("expr") for t in typed[1:]] == ["ag_page(2)", "ag_page(3)"]
    assert ping.lines[0].startswith("pong version=1.6.0") and len(libs.lines) == 96
    assert version.lines[0].startswith("VERSION")
    assert virtuoso.calls == ["ag_ping()", "ag_listLibs()", "ag_version_info()",
                              "ag_page(2)", "ag_page(3)"]
    rows = [e for e in _journal(tmp_path) if e["kind"] == "skill" and e.get("batch")]
    assert [r["expr"] for r in rows] == ["ag_ping()", "ag_listLibs()", "ag_version_info()"]
    assert {r["via"] for r in rows} == {"typed"} and {r["batch"] for r in rows} == {
        ping.token.split(".")[0]}


def test_an_error_in_a_batch_stays_with_its_call(tmp_path) -> None:
    ciw, virtuoso, typed, _ = _batching(tmp_path)
    virtuoso.undefined = {"bfNoSuch"}
    a, b, c = ciw.run_many(["ag_ping()", "bfNoSuch(1)", "ag_version_info()"])
    assert [a.status, b.status, c.status] == ["OK", "ERR", "OK"]
    assert "undefined function - bfNoSuch" in b.text and c.lines[0].startswith("VERSION")
    assert len(typed) == 1 and virtuoso.calls == ["ag_ping()", "bfNoSuch(1)",
                                                  "ag_version_info()"]


def test_a_batch_with_a_wrong_checksum_runs_none_of_it(tmp_path) -> None:
    ciw, virtuoso, typed, _ = _batching(tmp_path)
    items = ciw.run_batch(["ag_ping()", "ag_listLibs()"], corrupt=True)
    assert all(isinstance(i, SkillError) and "checksum" in str(i) for i in items)
    assert "NONE of it was evaluated" in str(items[0])
    assert virtuoso.calls == [] and len(typed) == 1
    later = ciw.run_many(["ag_ping()", "ag_ping()", "ag_ping()"])
    assert all(r.ok for r in later)                    # the next batch is sent as usual


def test_batches_are_cut_by_count_and_by_length(tmp_path) -> None:
    ciw, virtuoso, typed, _ = _batching(tmp_path)
    items = ciw.run_many(["ag_ping()"] * 45)
    assert [len(b) for b in virtuoso.batches] == [TYPED_BATCH, TYPED_BATCH, 5]
    # Three lines, and the second page of each full batch's answer (60 lines).
    assert len(typed) == 5 and all(i.ok for i in items)
    virtuoso.batches.clear()
    typed.clear()
    long = 'strlen("' + "x" * (MAX_EXPR_CHARS // 2 - 20) + '")'
    items = ciw.run_many([long] * 5)
    assert [len(b) for b in virtuoso.batches] == [2, 2] and len(typed) == 3   # and 1 alone
    assert all(len(line) <= TYPED_BATCH_CHARS for line in typed) and all(i.ok for i in items)
    assert unescape_skill_string(AG_RQ.match(typed[-1]).group("expr")) == long


def test_no_batches_before_agent_il_1_6_or_with_batches_turned_off(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    virtuoso.version = "1.5.0"
    assert all(r.ok for r in ciw.run_many(["ag_ping()"] * 3))
    assert virtuoso.batches == [] and ciw.agent_version == "1.5.0"
    with pytest.raises(VVError, match="at most 20"):
        ciw.run_batch(["ag_ping()"] * 21)
    ciw, virtuoso, typed, cfg = _batching(tmp_path)
    cfg.typing.batch = False
    assert all(r.ok for r in ciw.run_many(["ag_ping()"] * 3))
    assert virtuoso.batches == [] and len(typed) == 3


def test_what_reads_another_calls_answer_cannot_go_in_a_batch(tmp_path) -> None:
    ciw, virtuoso, typed, _ = _batching(tmp_path)
    with pytest.raises(VVError, match="expression 2 of 2 .nothing in the batch was sent.: "
                                      "ag_page cannot go in a batch"):
        ciw.run_many(["ag_ping()", "ag_page(2)"])
    with pytest.raises(VVError, match="ag_rqMany cannot go in a batch"):
        ciw.run_batch(['ag_rqMany("t" 1 1 list("1"))'])
    assert typed == [] and virtuoso.calls == []


def test_a_batch_that_gets_no_answer_says_which_calls_may_have_run(tmp_path) -> None:
    ciw, virtuoso, typed, cfg = _batching(tmp_path)
    cfg.set_region("output", 0, 0, 400, 200)          # so the OCR fallback is reachable
    ciw.diagnose = lambda: "Virtuoso is busy"
    virtuoso.busy_calls = 1                           # the batch never answers
    items = ciw.run_many(["ag_ping()"] * (TYPED_BATCH + 3), timeout_s=1.0)
    assert items[0].code == "skill_timeout" and "Virtuoso is busy" in str(items[0])
    assert {i.code for i in items[1:TYPED_BATCH]} == {"batch_answer_lost"}
    assert "may have run" in str(items[1])
    assert {i.code for i in items[TYPED_BATCH:]} == {"not_run"}
    assert "call 1 of the batch failed" in str(items[TYPED_BATCH])
    assert len(typed) == 1 and len(virtuoso.batches) == 1 and virtuoso.calls == []


def test_a_batch_answer_that_cannot_be_split_loses_its_calls(tmp_path, monkeypatch) -> None:
    import fake_ciw
    ciw, _, _, _ = _batching(tmp_path)
    monkeypatch.setattr(fake_ciw, "CALL_FMT", "<<CALL %d of %d st=%s lines=%d>>")
    items = ciw.run_many(["ag_ping()", "ag_ping()", "ag_ping()"])
    assert [i.code for i in items] == ["batch_answer_lost"] * 3
    assert "could not be told apart" in str(items[0])


def test_empty_lines_are_kept_when_the_page_counts_them(tmp_path) -> None:
    ciw, virtuoso, _, _ = _batching(tmp_path)
    virtuoso.token, virtuoso.lines = "ab12", ["", "x", "", "y", ""]
    virtuoso._write_page(1, "OK")
    assert ciw._parse(virtuoso.out, "ab12", None).lines == ["", "x", "", "y", ""]
    assert ciw._parse(virtuoso.out, "ab12", None, lenient=True).lines == ["x", "", "y"]
    real = virtuoso._evaluate
    virtuoso._evaluate = lambda expr: (virtuoso._emit(["", "gap", ""]) if expr == "bfGaps()"
                                       else real(expr))
    a, b, c = ciw.run_many(["bfGaps()", "ag_ping()", "bfGaps()"])
    assert a.lines == c.lines == ["", "gap", ""] and b.lines[0].startswith("pong")


def test_split_batch_takes_each_call_whole_and_stops_at_one_that_is_not() -> None:
    lines = ["<<CALL 1/3 st=OK lines=1>>", "3",
             "<<CALL 2/3 st=ERR lines=2>>", "SKILL error:", "boom",
             "<<CALL 3/3 st=OK lines=0>>"]
    assert split_batch(lines, 3) == [("OK", ["3"]), ("ERR", ["SKILL error:", "boom"]),
                                     ("OK", [])]
    assert split_batch(lines[:4], 3) == [("OK", ["3"])]           # call 2 cut short
    assert split_batch(lines[2:], 3) == []                        # not call 1 first
    assert split_batch(lines, 4) == []                            # another batch's count
    assert agent_version("1.6.0") == (1, 6, 0) >= BATCH_SINCE > agent_version("1.5.9")
    assert agent_version(None) == agent_version("x.y") == ()
