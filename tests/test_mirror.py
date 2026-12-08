"""The schematic mirror: a cell or instance read once is answered from its
copy, checked against Virtuoso with one short call, and never served past a
change it could have seen (mirror.py, agent.il's ag_schSync and ag_instSync).
The fake Virtuoso's change stamp is always right; tests/test_stamp_rules.py
checks agent.il's stamp rules themselves."""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest
from bifrost_mcp.ciw import Ciw, SkillApi
from bifrost_mcp.config import Config
from bifrost_mcp.errors import SkillTimeout
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.mirror import Mirror
from fake_ciw import AGENT_IL, FakePixelChannel, FakeVirtuoso
from fakes import FakeLink, FakeShell


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _tee(link: FakeLink, virtuoso: FakeVirtuoso):
    """Route typed lines into the fake Virtuoso (as test_ciw does)."""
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


def rig(tmp_path, virtuoso: FakeVirtuoso | None = None, *, stamp_proven: bool = True):
    """A mirror on a fake Virtuoso. STAMP_PROVEN stands for a release whose
    skill_selftest stamp check passed; False keeps the default, which waits
    for that check."""
    cfg = Config()
    cfg.mirror.stamp_needs_selftest = not stamp_proven
    cfg.set_point("ciw_input", 500, 900)
    cfg.typing.key_delay_s = cfg.typing.newline_delay_s = 0
    cfg.typing.chunk_pause_s = cfg.typing.focus_settle_s = 0
    cfg.safety.actions_per_minute = 100000
    virtuoso = virtuoso or FakeVirtuoso()
    link = FakeLink(FakeShell())
    link.type_text = _tee(link, virtuoso)
    guard = Guard(cfg)
    pixel = FakePixelChannel(virtuoso)
    ciw = Ciw(link, cfg, guard, Journal(tmp_path / "j.jsonl"), pixel)
    clock = Clock()
    mirror = Mirror(SkillApi(ciw, guard), cfg, clock=clock)
    return mirror, virtuoso, clock, pixel


def _syncs(virtuoso: FakeVirtuoso) -> list[str]:
    return [c for c in virtuoso.calls if c.startswith("ag_schSync(")]


def test_the_first_read_brings_the_whole_cell_and_keeps_it(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    result = mirror.read("demo_lib", "ota")
    assert result.ok and result.lines == virtuoso.netlist("demo_lib", "ota")
    assert result.mirror == {"answer": "read", "version": 1, "kept": True}
    assert _syncs(virtuoso) == [f'ag_schSync("{mirror.key}" "demo_lib" "ota" "schematic" 0)']
    assert ("demo_lib", "ota", "schematic") in mirror.copies


def test_a_second_read_inside_the_trust_window_makes_no_call(tmp_path) -> None:
    mirror, virtuoso, clock, pixel = rig(tmp_path)
    first = mirror.read("demo_lib", "ota")
    calls, reads = len(virtuoso.calls), pixel.reads
    clock.t += 5.0
    second = mirror.read("demo_lib", "ota")
    assert len(virtuoso.calls) == calls and pixel.reads == reads    # no round trip
    assert second.lines == first.lines and second.exact
    assert second.source == "mirror"
    assert second.mirror == {"answer": "copy", "version": 1, "checked_s_ago": 5.0}
    assert mirror.answers["copy"] == 1


def test_after_the_window_one_short_call_checks_the_copy(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    clock.t += mirror.cfg.mirror.trust_s + 1
    result = mirror.read("demo_lib", "ota")
    assert _syncs(virtuoso)[-1].endswith('"schematic" 1)')    # the version held
    assert virtuoso.lines == ["MIRROR same 1 stamp"]          # all that came back
    assert result.mirror["answer"] == "same" and result.mirror["checked_s_ago"] == 0.0
    assert result.mirror["checked_by"] == "stamp"
    assert result.lines == virtuoso.netlist("demo_lib", "ota")


def test_a_change_made_in_virtuoso_shows_at_the_next_check(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    virtuoso.devices["M1"]["w"] = "2.4u"                      # the designer's edit
    clock.t += 3.0
    inside = mirror.read("demo_lib", "ota")                   # the window: not yet
    assert "w=1.2u" in inside.text and inside.mirror["checked_s_ago"] == 3.0
    clock.t += mirror.cfg.mirror.trust_s
    after = mirror.read("demo_lib", "ota")                    # the next turn
    assert after.mirror == {"answer": "read", "version": 2, "kept": True}
    assert "I M1 pdk_lib/nmos_lvt w=2.4u" in after.text
    assert after.lines == virtuoso.netlist("demo_lib", "ota")


def test_fresh_checks_at_once(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    virtuoso.devices["M2"]["nf"] = "8"
    result = mirror.read("demo_lib", "ota", fresh=True)
    assert result.mirror["answer"] == "read" and "nf=8" in result.text


def test_distrust_makes_every_copy_check_first(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    mirror.read("demo_lib", "bias")
    mirror.distrust()
    assert mirror.read("demo_lib", "ota").mirror["answer"] == "same"
    assert mirror.read("demo_lib", "bias").mirror["answer"] == "same"
    assert len(_syncs(virtuoso)) == 4


def test_a_check_that_failed_drops_the_copy_and_asks_for_the_whole_cell(
        tmp_path, monkeypatch) -> None:
    """The call may have run and moved Virtuoso's copy on: never trust ours after."""
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    run = mirror.api.ciw.run

    def lost(expr, **kw):
        run(expr, **kw)                       # Virtuoso ran it ...
        raise SkillTimeout("no answer")       # ... and the answer never came
    monkeypatch.setattr(mirror.api.ciw, "run", lost)
    with pytest.raises(SkillTimeout):
        mirror.read("demo_lib", "ota", fresh=True)
    assert mirror.copies == {}
    monkeypatch.setattr(mirror.api.ciw, "run", run)
    result = mirror.read("demo_lib", "ota")
    assert _syncs(virtuoso)[-1].endswith('"schematic" 0)')
    assert result.mirror["answer"] == "read" and result.lines == virtuoso.netlist(
        "demo_lib", "ota")


def test_an_older_agent_il_turns_the_mirror_off_and_reads_as_before(tmp_path) -> None:
    virtuoso = FakeVirtuoso(undefined={"ag_schSync"})
    mirror, virtuoso, _, _ = rig(tmp_path, virtuoso)
    first = mirror.read("demo_lib", "ota")
    assert first.ok and first.lines == virtuoso.netlist("demo_lib", "ota")
    assert first.mirror is None and not mirror.enabled
    assert "ag_schSync" in mirror.off_reason
    mirror.read("demo_lib", "ota")
    names = [c.split("(")[0] for c in virtuoso.calls]
    assert names == ["ag_schSync", "ag_getSch", "ag_getSch"]   # tried once only
    virtuoso.undefined.clear()                                 # load_skill again
    mirror.reset()
    assert mirror.enabled and mirror.read("demo_lib", "ota").mirror["answer"] == "read"


def test_a_cell_that_cannot_be_opened_answers_as_ag_getSch_does(tmp_path) -> None:
    mirror, _, _, _ = rig(tmp_path, FakeVirtuoso(missing={"demo_lib/gone"}))
    result = mirror.read("demo_lib", "gone")
    assert result.status == "ERR" and "cannot open demo_lib/gone" in result.text
    assert mirror.copies == {} and mirror.enabled


def test_a_long_cell_is_read_page_by_page_and_its_check_is_one_page(tmp_path) -> None:
    virtuoso = FakeVirtuoso()
    for i in range(100):
        virtuoso.devices[f"MX{i}"] = {"master": "pdk_lib/nmos", "w": "1u", "l": "1u",
                                      "conns": "D=a G=b S=c B=VSS"}
    mirror, virtuoso, clock, pixel = rig(tmp_path, virtuoso)
    result = mirror.read("demo_lib", "big")
    assert len(result.lines) == 107 and result.page == result.pages == 3
    assert pixel.reads == 3                                    # three pages typed for
    clock.t += mirror.cfg.mirror.trust_s + 1
    again = mirror.read("demo_lib", "big")
    assert pixel.reads == 4 and again.mirror["answer"] == "same"   # one page
    assert again.lines == result.lines


def test_switched_off_in_the_config_it_reads_as_before(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.cfg.mirror.enabled = False
    mirror.read("demo_lib", "ota")
    mirror.read("demo_lib", "ota")
    assert [c.split("(")[0] for c in virtuoso.calls] == ["ag_getSch", "ag_getSch"]
    assert mirror.copies == {} and mirror.answers["plain"] == 2


def test_a_trust_of_zero_checks_every_read(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.cfg.mirror.trust_s = 0
    mirror.read("demo_lib", "ota")
    mirror.read("demo_lib", "ota")
    assert len(_syncs(virtuoso)) == 2


def test_only_an_exact_read_is_kept(tmp_path, monkeypatch) -> None:
    mirror, _, _, _ = rig(tmp_path)
    whole = mirror.api.ciw.read_all_pages
    monkeypatch.setattr(mirror.api.ciw, "read_all_pages",
                        lambda first, **kw: replace(whole(first, **kw), exact=False))
    result = mirror.read("demo_lib", "ota")
    assert result.mirror["kept"] is False and mirror.copies == {}


def test_each_session_has_its_own_copies_in_virtuoso(tmp_path) -> None:
    one, virtuoso, clock, _ = rig(tmp_path)
    two = Mirror(one.api, one.cfg, clock=clock)
    assert one.key != two.key
    one.read("demo_lib", "ota")
    two.read("demo_lib", "ota")
    one.distrust()
    assert one.read("demo_lib", "ota").mirror["answer"] == "same"
    assert len(virtuoso.mirror) == 2


def test_an_answer_is_a_copy_not_the_kept_lines(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota").lines.append("junk")
    served = mirror.read("demo_lib", "ota")
    served.lines.clear()
    assert mirror.read("demo_lib", "ota").lines == virtuoso.netlist("demo_lib", "ota")


def _body(name: str) -> str:
    start = AGENT_IL.index(f"procedure( {name}(")
    return AGENT_IL[start:AGENT_IL.index("\nprocedure(", start + 1)]


def test_agent_il_reads_through_one_procedure_for_both(tmp_path) -> None:
    """A plain read and a mirror check must print the same text, so both go
    through ag_schLines (a cell) or ag_instLines (an instance)."""
    assert "ag_schLines(lib cell view)" in _body("ag_getSch")
    assert "ag_instLines(lib cell inst view)" in _body("ag_getInst")
    check = _body("ag_mirrorCheck")
    assert "ag_schLines(lib cell view)" in check
    assert "ag_instLines(lib cell inst view)" in check
    assert "ag_mirrorCheck(" in _body("ag_schSync") and "ag_mirrorCheck(" in _body("ag_instSync")
    assert re.search(r'ag_mirror = makeTable\("ag_mirror" nil\)', AGENT_IL)


def test_the_mirror_setting_is_saved_and_loaded(tmp_path) -> None:
    cfg = Config()
    cfg.mirror.trust_s = 2.5
    cfg.mirror.stamp_s = 30.0
    cfg.mirror.enabled = False
    path = cfg.save(tmp_path / "config.json")
    loaded = Config.load(path)
    assert loaded.mirror.trust_s == 2.5 and loaded.mirror.enabled is False
    assert loaded.mirror.stamp_s == 30.0


def test_a_write_inside_one_tool_ends_the_trust(tmp_path) -> None:
    """skill_selftest writes a cell and reads it again inside one tool. A call
    that may write ends the trust as it is sent (Ciw.on_call), not only when
    a tool ends, so the read after it checks and shows the change."""
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.api.ciw.on_call = mirror.saw_call
    mirror.read("agent_scratch", "ota_5t")
    mirror.api.list_libs()                                   # a read: still trusted
    assert mirror.read("agent_scratch", "ota_5t").mirror["answer"] == "copy"
    mirror.api.set_param("agent_scratch", "ota_5t", "M1", "w", "2.4u", confirm=True)
    after = mirror.read("agent_scratch", "ota_5t")
    assert after.mirror["answer"] == "read" and "w=2.4u" in after.text


@pytest.mark.parametrize("expr, trusted", [
    ('ag_getSch("demo_lib" "ota" "schematic")', True),
    ('ag_schSync("k" "demo_lib" "ota" "schematic" 1 "stamp")', True),
    ('ag_txPlan("ab12" "M1 w 2.4u 1.2u")', True),
    ('list(ag_sameValue("1.2u" "1.2e-06"))', True),
    ('ag_txCommit("ab12" "demo_lib" "ota" "schematic" 1 "M1 w 2.4u 1.2u")', False),
    ('ag_setParam("demo_lib" "ota" "M1" "w" "2u" "schematic")', False),
    ('ag_check("demo_lib" "ota" "schematic")', False),
    ('dbSave(cv)', False),
    ('ag_getSch("demo_lib" "ota" "schematic") && dbSave(cv)', False),
    ('inst~>w = "2u"', False),                    # no call at all: cannot tell
])
def test_only_a_call_that_only_reads_keeps_the_trust(tmp_path, expr, trusted) -> None:
    mirror, _, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    mirror.saw_call(expr)
    assert (mirror.read("demo_lib", "ota").mirror["answer"] == "copy") is trusted


# -- through the tools -------------------------------------------------------
@pytest.fixture
def tools(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv

    mirror, virtuoso, clock, _ = rig(tmp_path)
    monkeypatch.setattr(srv.SESSION, "mirror", mirror)
    return srv, mirror, virtuoso, clock


def test_the_read_tools_answer_from_the_mirror(tools) -> None:
    srv, _, virtuoso, _ = tools
    first = json.loads(srv.get_schematic("demo_lib", "ota"))
    assert first["mirror"]["answer"] == "read" and "more" not in first
    calls = len(virtuoso.calls)
    analysed = json.loads(srv.analyse_circuit("demo_lib", "ota"))
    reviewed = json.loads(srv.review_schematic("demo_lib", "ota"))
    again = json.loads(srv.get_schematic("demo_lib", "ota"))
    assert len(virtuoso.calls) == calls                       # three reads, no call
    assert analysed["mirror"]["answer"] == reviewed["mirror"]["answer"] == "copy"
    assert again["read_via"] == "mirror" and again["lines"] == first["lines"]
    checked = json.loads(srv.get_schematic("demo_lib", "ota", fresh=True))
    assert checked["mirror"]["answer"] == "same"


def test_a_transaction_through_the_tools_commits_in_one_call(tools, monkeypatch) -> None:
    """tx_begin reads through the mirror and keeps its copy trusted; tx_commit
    lands the plan in one call and ends the trust, so the next read shows the
    new values."""
    from bifrost_mcp.transaction import TransactionStore

    srv, mirror, virtuoso, _ = tools
    for name, value in (("skill", mirror.api), ("guard", mirror.api.guard),
                        ("cfg", mirror.cfg), ("transactions", TransactionStore())):
        monkeypatch.setattr(srv.SESSION, name, value)
    assert json.loads(srv.tx_begin("widen", "agent_scratch", "ota_5t"))["state"] == "open"
    srv.tx_stage("widen", "M1", "w", "2.4u")
    srv.tx_stage("widen", "M2", "w", "2.4u")
    calls = len(virtuoso.calls)
    assert json.loads(srv.get_schematic("agent_scratch", "ota_5t"))["mirror"]["answer"] == "copy"
    assert len(virtuoso.calls) == calls                       # still trusted: no call
    out = json.loads(srv.tx_commit("widen", confirm=True))
    assert out["state"] == "committed" and out["how"] == "one_trip"
    assert len(virtuoso.calls) == calls + 1
    after = json.loads(srv.get_schematic("agent_scratch", "ota_5t"))
    assert after["mirror"]["answer"] == "read" and "w=2.4u" in " ".join(after["lines"])
    assert srv.SESSION.status()["transactions"] == {
        "one_trip": True, "one_trip_missing": None, "open": []}


def test_a_tool_that_could_change_a_design_ends_the_trust(tools) -> None:
    srv, _, _, _ = tools
    srv.get_schematic("demo_lib", "ota")
    srv.resume()                         # not a read: anything may have changed
    after = json.loads(srv.get_schematic("demo_lib", "ota"))
    assert after["mirror"]["answer"] == "same"
    srv.journal_tail()                   # a read: the copy stays trusted
    assert json.loads(srv.get_schematic("demo_lib", "ota"))["mirror"]["answer"] == "copy"


def test_the_trusted_tools_are_tools_and_none_of_them_writes() -> None:
    from bifrost_mcp import server as srv

    registered = set(srv.mcp._tool_manager._tools)
    assert srv.MIRROR_KEEPS <= registered
    # tx_begin only reads (checked, fresh=True) and tx_stage calls nothing.
    writers = {
        "set_param", "tx_commit", "tx_revert", "copy_cell",
        "check_and_save", "check_schematic", "build_schematic", "build_testbench",
        "migrate_cell", "maestro_run", "run_ocean", "skill_run", "skill_batch",
        "shell_run", "shell_capture", "terminal_run", "terminal_upload",
        "sos_checkout", "sos_checkin", "load_skill", "skill_bootstrap",
        "propose_sizing", "drc_run", "lvs_run", "farm_run", "vnc_type", "vnc_key",
        "vnc_click",
    }
    assert writers <= registered and not (srv.MIRROR_KEEPS & writers)


# -- the change stamp (agent.il 1.4.0) ----------------------------------------
def _modes(virtuoso: FakeVirtuoso) -> list[str]:
    """How each check asked Virtuoso to check: its mode argument, if any."""
    out = []
    for call in virtuoso.calls:
        if call.startswith(("ag_schSync(", "ag_instSync(")):
            m = re.search(r'(\d+)(?: "(\w+)")?\)$', call)
            out.append(m.group(2) or "-")
    return out


def test_a_check_the_stamp_answers_does_not_read_the_cell(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    assert virtuoso.cell_reads == 1
    for _ in range(3):
        clock.t += mirror.cfg.mirror.trust_s + 1
        assert mirror.read("demo_lib", "ota").mirror["checked_by"] == "stamp"
    assert virtuoso.cell_reads == 1                          # three checks, no read
    assert mirror.checked_by == {"stamp": 3, "read": 1}
    assert _modes(virtuoso) == ["-", "-", "-", "-"]           # 1.4.0 uses the stamp by itself


def test_the_stamp_answers_for_stamp_s_then_the_cell_is_compared_again(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.cfg.mirror.stamp_s = 30.0
    mirror.read("demo_lib", "ota")                            # compared at t
    clock.t += 15
    assert mirror.read("demo_lib", "ota").mirror["checked_by"] == "stamp"
    clock.t += 16                                             # 31 s since compared
    again = mirror.read("demo_lib", "ota")
    assert again.mirror["checked_by"] == "read" and _modes(virtuoso)[-1] == "read"
    assert virtuoso.cell_reads == 2
    clock.t += 11                                             # compared 11 s ago
    assert mirror.read("demo_lib", "ota").mirror["checked_by"] == "stamp"


def test_fresh_reads_the_cell_whatever_the_stamp_says(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    result = mirror.read("demo_lib", "ota", fresh=True)
    assert result.mirror["answer"] == "same" and result.mirror["checked_by"] == "read"
    assert _modes(virtuoso) == ["-", "read"] and virtuoso.cell_reads == 2


def test_a_stamp_s_of_zero_reads_the_cell_at_every_check(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.cfg.mirror.stamp_s = 0
    for _ in range(3):
        mirror.read("demo_lib", "ota")
        clock.t += mirror.cfg.mirror.trust_s + 1
    assert mirror.stamp_off_reason == "mirror.stamp_s is 0"
    assert _modes(virtuoso) == ["-", "read", "read"] and mirror.checked_by["stamp"] == 0


def test_a_record_that_refuses_the_stamp_makes_every_check_read(tmp_path) -> None:
    from bifrost_mcp.selftest import Gate

    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    mirror.api.ciw.gate = Gate("IC-test", broken={"ag_viewStamp": {
        "state": "broken", "why": ["its behaviour check 'stamp' failed: modified flag not seen"]}})
    clock.t += mirror.cfg.mirror.trust_s + 1
    result = mirror.read("demo_lib", "ota")
    assert result.mirror["checked_by"] == "read" and _modes(virtuoso)[-1] == "read"
    assert "modified flag not seen" in mirror.stamp_off_reason
    assert mirror.enabled                                     # the mirror itself stays on


def test_by_default_the_stamp_waits_for_the_self_test_on_this_release(tmp_path) -> None:
    """Until skill_selftest's stamp check has passed on this release, with
    this agent.il, every check reads the cell; then the stamp answers."""
    from bifrost_mcp import selftest
    from bifrost_mcp.selftest import Gate

    mirror, virtuoso, clock, _ = rig(tmp_path, stamp_proven=False)
    assert Config().mirror.stamp_needs_selftest is True
    mirror.read("demo_lib", "ota")
    for _ in range(2):
        clock.t += mirror.cfg.mirror.trust_s + 1
        assert mirror.read("demo_lib", "ota").mirror["checked_by"] == "read"
    assert "skill_selftest" in mirror.stamp_off_reason
    assert _modes(virtuoso) == ["-", "read", "read"] and virtuoso.cell_reads == 3

    deps, agent_hash, _ = selftest.agent_dependencies()
    stamp_procs = dict((n, p) for n, p, _ in selftest.PROBES)["stamp"]
    record = {"release": "IC-test", "agent": {"hash": agent_hash},
              "probes": [{"name": "stamp", "ok": True, "procedures": list(stamp_procs)}]}
    mirror.api.ciw.gate = Gate.from_record(record, deps, agent_hash)
    assert "ag_viewStamp" in mirror.api.ciw.gate.works and mirror.stamp_off_reason is None
    clock.t += mirror.cfg.mirror.trust_s + 1
    assert mirror.read("demo_lib", "ota").mirror["checked_by"] == "stamp"
    assert virtuoso.cell_reads == 3

    other = {**record, "agent": {"hash": "another agent.il"}}
    mirror.api.ciw.gate = Gate.from_record(other, deps, agent_hash)
    assert "skill_selftest" in mirror.stamp_off_reason        # a check with another agent.il


def test_a_stamp_answer_to_a_wanted_read_is_asked_again(tmp_path) -> None:
    """An agent.il 1.4.0 loaded behind the session's back is not sent the
    mode, takes the check by stamp, and is asked again, saying read."""
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    mirror.modes = False                       # as if 1.3.0 had answered so far
    result = mirror.read("demo_lib", "ota", fresh=True)
    assert result.mirror["checked_by"] == "read" and _modes(virtuoso) == ["-", "-", "read"]
    assert virtuoso.cell_reads == 2 and mirror.modes


def test_an_agent_il_1_3_0_checks_by_reading_and_is_never_sent_a_mode(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path, FakeVirtuoso(old_sync=True))
    mirror.read("demo_lib", "ota")
    clock.t += mirror.cfg.mirror.trust_s + 1
    same = mirror.read("demo_lib", "ota")
    fresh = mirror.read("demo_lib", "ota", fresh=True)
    assert virtuoso.lines == ["MIRROR same 1"]
    assert same.mirror["checked_by"] == fresh.mirror["checked_by"] == "read"
    assert _modes(virtuoso) == ["-", "-", "-"] and not mirror.modes
    assert mirror.enabled and virtuoso.cell_reads == 3


def test_a_mode_is_sent_only_once_agent_il_has_said_how_it_checks(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    assert not mirror.modes
    mirror.read("demo_lib", "ota", fresh=True)                # nothing held yet: no mode
    assert mirror.modes and _modes(virtuoso) == ["-"]
    mirror.read("demo_lib", "ota", fresh=True)
    assert _modes(virtuoso) == ["-", "read"]
    mirror.reset()                                            # load_skill: maybe another
    assert not mirror.modes


# -- get_instance ---------------------------------------------------------------
def _inst_syncs(virtuoso: FakeVirtuoso) -> list[str]:
    return [c for c in virtuoso.calls if c.startswith("ag_instSync(")]


def test_an_instance_is_kept_and_answered_from_its_copy(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    first = mirror.read_instance("demo_lib", "ota", "M1")
    assert first.ok and first.lines == virtuoso.instance("M1")
    assert first.mirror == {"answer": "read", "version": 1, "kept": True}
    assert _inst_syncs(virtuoso) == [
        f'ag_instSync("{mirror.key}" "demo_lib" "ota" "M1" "schematic" 0 "stamp")']
    calls = len(virtuoso.calls)
    clock.t += 2
    again = mirror.read_instance("demo_lib", "ota", "M1")
    assert len(virtuoso.calls) == calls and again.mirror["answer"] == "copy"
    assert again.lines == first.lines
    assert mirror.instance_answers == {"copy": 1, "same": 0, "read": 1, "plain": 0}
    assert mirror.answers == {"copy": 0, "same": 0, "read": 0, "plain": 0}


def test_an_instance_change_shows_at_the_next_check(tmp_path) -> None:
    mirror, virtuoso, clock, _ = rig(tmp_path)
    mirror.read_instance("demo_lib", "ota", "M2")
    clock.t += mirror.cfg.mirror.trust_s + 1
    assert mirror.read_instance("demo_lib", "ota", "M2").mirror["checked_by"] == "stamp"
    virtuoso.devices["M2"]["l"] = "240n"                      # the designer's edit
    clock.t += mirror.cfg.mirror.trust_s + 1
    after = mirror.read_instance("demo_lib", "ota", "M2")
    assert after.mirror == {"answer": "read", "version": 2, "kept": True}
    assert "P l = 240n" in after.lines


def test_a_cell_and_its_instances_are_separate_copies(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read("demo_lib", "ota")
    mirror.read_instance("demo_lib", "ota", "M1")
    mirror.read_instance("demo_lib", "ota", "M5")
    assert set(mirror.copies) == {("demo_lib", "ota", "schematic"),
                                  ("demo_lib", "ota", "schematic", "M1"),
                                  ("demo_lib", "ota", "schematic", "M5")}
    assert len(virtuoso.mirror) == 3
    mirror.distrust()                                          # a write: all of them check
    assert {mirror.read_instance("demo_lib", "ota", "M1").mirror["answer"],
            mirror.read("demo_lib", "ota").mirror["answer"]} == {"same"}


def test_an_instance_that_is_not_there_answers_as_ag_getInst_does(tmp_path) -> None:
    mirror, _, _, _ = rig(tmp_path)
    result = mirror.read_instance("demo_lib", "ota", "M9")
    assert result.status == "ERR" and "no instance named M9" in result.text
    assert mirror.copies == {} and mirror.instances_enabled


def test_an_agent_il_without_ag_instSync_reads_instances_as_before(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path, FakeVirtuoso(old_sync=True))
    first = mirror.read_instance("demo_lib", "ota", "M1")
    assert first.ok and first.lines == virtuoso.instance("M1") and first.mirror is None
    assert "ag_instSync" in mirror.instance_off_reason
    assert mirror.enabled and not mirror.instances_enabled    # cells are still mirrored
    mirror.read_instance("demo_lib", "ota", "M1")
    names = [c.split("(")[0] for c in virtuoso.calls]
    assert names == ["ag_instSync", "ag_getInst", "ag_getInst"]   # tried once only
    assert mirror.read("demo_lib", "ota").mirror["answer"] == "read"
    mirror.reset()
    assert mirror.instance_off_reason is None


def test_a_write_reads_its_value_back_from_virtuoso_never_from_the_mirror(tmp_path) -> None:
    mirror, virtuoso, _, _ = rig(tmp_path)
    mirror.read_instance("agent_scratch", "ota", "M1")
    result = mirror.api.set_param("agent_scratch", "ota", "M1", "w", "2u", confirm=True)
    assert result.verification.ok
    after = virtuoso.calls[virtuoso.calls.index(next(
        c for c in virtuoso.calls if c.startswith("ag_setParam("))) + 1:]
    assert [c.split("(")[0] for c in after] == ["ag_getInst"]


def test_the_get_instance_tool_answers_from_the_mirror(tools) -> None:
    srv, mirror, virtuoso, _ = tools
    first = json.loads(srv.get_instance("demo_lib", "ota", "M1"))
    assert first["mirror"]["answer"] == "read"
    calls = len(virtuoso.calls)
    again = json.loads(srv.get_instance("demo_lib", "ota", "M1"))
    assert len(virtuoso.calls) == calls and again["mirror"]["answer"] == "copy"
    checked = json.loads(srv.get_instance("demo_lib", "ota", "M1", fresh=True))
    assert checked["mirror"]["answer"] == "same" and checked["mirror"]["checked_by"] == "read"
    srv.resume()                                               # not a read: checks again
    assert json.loads(srv.get_instance("demo_lib", "ota", "M1"))["mirror"]["answer"] == "same"
