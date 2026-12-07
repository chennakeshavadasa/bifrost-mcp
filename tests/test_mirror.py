"""The schematic mirror: a cell read once is answered from its copy, checked
against Virtuoso with one short call, and never served past a change it
could have seen (mirror.py, agent.il's ag_schSync)."""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest
from fake_ciw import AGENT_IL, FakePixelChannel, FakeVirtuoso
from fakes import FakeLink, FakeShell

from bifrost_mcp.ciw import Ciw, SkillApi
from bifrost_mcp.config import Config
from bifrost_mcp.errors import SkillTimeout
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.mirror import Mirror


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


def rig(tmp_path, virtuoso: FakeVirtuoso | None = None):
    cfg = Config()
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
    assert virtuoso.lines == ["MIRROR same 1"]                # all that came back
    assert result.mirror["answer"] == "same" and result.mirror["checked_s_ago"] == 0.0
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
    mirror, virtuoso, _, _ = rig(tmp_path, FakeVirtuoso(missing={"demo_lib/gone"}))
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


def test_agent_il_reads_through_one_procedure_for_both(tmp_path) -> None:
    """ag_getSch and ag_schSync must print the same text, so both call ag_schLines."""
    for name in ("ag_getSch", "ag_schSync"):
        start = AGENT_IL.index(f"procedure( {name}(")
        body = AGENT_IL[start:AGENT_IL.index("\nprocedure(", start + 1)]
        assert "ag_schLines(lib cell view)" in body, name
    assert re.search(r'ag_mirror = makeTable\("ag_mirror" nil\)', AGENT_IL)


def test_the_mirror_setting_is_saved_and_loaded(tmp_path) -> None:
    cfg = Config()
    cfg.mirror.trust_s = 2.5
    cfg.mirror.enabled = False
    path = cfg.save(tmp_path / "config.json")
    loaded = Config.load(path)
    assert loaded.mirror.trust_s == 2.5 and loaded.mirror.enabled is False


# -- through the tools -------------------------------------------------------
@pytest.fixture
def tools(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv

    mirror, virtuoso, clock, _ = rig(tmp_path)
    monkeypatch.setattr(srv.SESSION, "mirror", mirror)
    return srv, mirror, virtuoso, clock


def test_the_read_tools_answer_from_the_mirror(tools) -> None:
    srv, mirror, virtuoso, clock = tools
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


def test_a_tool_that_could_change_a_design_ends_the_trust(tools) -> None:
    srv, mirror, virtuoso, clock = tools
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
    writers = {
        "set_param", "tx_begin", "tx_stage", "tx_commit", "tx_revert", "copy_cell",
        "check_and_save", "check_schematic", "build_schematic", "build_testbench",
        "migrate_cell", "maestro_run", "run_ocean", "skill_run", "skill_batch",
        "shell_run", "shell_capture", "terminal_run", "terminal_upload",
        "sos_checkout", "sos_checkin", "load_skill", "skill_bootstrap",
        "propose_sizing", "drc_run", "lvs_run", "farm_run", "vnc_type", "vnc_key",
        "vnc_click",
    }
    assert writers <= registered and not (srv.MIRROR_KEEPS & writers)
