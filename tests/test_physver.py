"""DRC and LVS: the run script, the control file, and reading the reports.

The generated script is run for real here, by sh, against stand-ins for
strmout, si and calibre that write what the real ones would. The reports are
written in Calibre's documented text formats with an invented cell; nothing
comes from a real deck or design.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest
from bifrost_mcp import physver
from bifrost_mcp.shell import is_read_only

RULES = "$PDK_ROOT/calibre/drc/rules.svrf"


def plan(kind="drc", **kw):
    args = {"lib": "agent_scratch", "cell": "ota", "rules": RULES,
            "workdir": "/proj/work", "run_dir": "~/.bifrost/pv/ota_drc"}
    args.update(kw)
    return physver.plan_run(kind, **args)


# ------------------------------------------------------------- the script
def test_a_drc_run_streams_out_then_runs_calibre_on_its_own_control_file() -> None:
    run = plan(layer_map="/pdk/layers.map", defines=["DUMMY_FILL"],
               variables={"VDD_LEVEL": "0.9"})
    text = run.script
    assert ("strmout -library agent_scratch -strmFile \"$RUN/ota.gds\" -topCell ota "
            "-view layout -logFile \"$RUN/strmout.log\" -layerMap /pdk/layers.map") in text
    assert 'LAYOUT PRIMARY "ota"' in text
    assert 'DRC RESULTS DATABASE "$RUN/drc.results" ASCII' in text
    assert "#DEFINE DUMMY_FILL\nVARIABLE VDD_LEVEL 0.9\nINCLUDE \"$PDK_ROOT" in text
    assert 'calibre -drc -hier -turbo 4 "$RUN/drc.svrf"' in text
    assert " si " not in text and run.log == "~/.bifrost/pv/ota_drc/run.log"


def test_an_lvs_run_netlists_the_schematic_with_si() -> None:
    text = plan("lvs", turbo=0, cdl_include="/pdk/source.added").script
    assert 'simSimulator = "auCdl"' in text and 'simRunDir = "$RUN/si"' in text
    assert 'incFILE = "/pdk/source.added"' in text
    assert 'si "$RUN/si" -batch -command netlist -cdslib "$WORK/cds.lib"' in text
    assert 'SOURCE PATH "$RUN/ota.cdl"' in text and 'LVS REPORT "$RUN/lvs.report"' in text
    assert 'calibre -lvs -hier -spice "$RUN/layout.sp" "$RUN/lvs.svrf"' in text


def test_an_lvs_run_can_take_a_cdl_that_exists() -> None:
    text = plan("lvs", cdl="/proj/net/ota.cdl").script
    assert "si.env" not in text and 'SOURCE PATH "/proj/net/ota.cdl"' in text


@pytest.mark.parametrize("kw, message", [
    ({"cell": "ota x"}, "cell"),
    ({"rules": "/pdk/my rules"}, "rules"),
    ({"rules": "/pdk/r'; rm x"}, "rules"),
    ({"workdir": ""}, "workdir"),
    ({"defines": ["A B"]}, "DEFINE"),
    ({"variables": {"X": "1; rm"}}, "VARIABLE"),
    ({"cdl": "/x.cdl"}, "for LVS"),
    ({"turbo": 99}, "turbo"),
])
def test_what_cannot_be_written_safely_is_refused(kw, message) -> None:
    with pytest.raises(physver.PvError, match=message):
        plan(**kw)


def test_the_readers_are_read_only_commands() -> None:
    for kind in physver.KINDS:
        command = physver.read_command(kind, "~/.bifrost/pv/ota_" + kind)
        assert is_read_only(command), command
        assert "\n" not in command


# --------------------------------------------- the script, run for real
FAKES = {
    "strmout": """
        import sys
        args = sys.argv[1:]
        open(args[args.index("-strmFile") + 1], "w").write("GDS")
    """,
    "si": """
        import re, sys
        env = open(sys.argv[1] + "/si.env").read()
        run = re.search(r'simRunDir = "(.*)"', env).group(1)
        name = re.search(r'hnlNetlistFileName = "(.*)"', env).group(1)
        open(run + "/" + name, "w").write(".SUBCKT ota\\n.ENDS\\n")
    """,
    "calibre": """
        import re, sys
        ctl = open(sys.argv[-1]).read()
        if "-drc" in sys.argv:
            path = re.search(r'DRC SUMMARY REPORT "(.*)"', ctl).group(1)
            open(path, "w").write(
                "RULECHECK M1.S.1 ....... TOTAL Result Count = 2 (2)\\n"
                "RULECHECK M1.W.1 ....... TOTAL Result Count = 0 (0)\\n"
                "TOTAL DRC Results Generated: 2 (2)\\n")
        else:
            assert re.search(r'SOURCE PATH "(.*)"', ctl).group(1).endswith(".cdl")
            path = re.search(r'LVS REPORT "(.*)"', ctl).group(1)
            open(path, "w").write("OVERALL COMPARISON RESULTS\\n#   CORRECT   #\\n")
    """,
}


@pytest.fixture
def box(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in FAKES.items():
        exe = bindir / name
        exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "work"
    work.mkdir()
    (work / "cds.lib").write_text("DEFINE agent_scratch ./agent_scratch\n")
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
           "HOME": str(tmp_path)}
    return SimpleNamespace(tmp=tmp_path, work=work, env=env)


def run_script(box, kind):
    run = plan(kind, workdir=str(box.work), run_dir=f"~/.bifrost/pv/ota_{kind}")
    script = box.tmp / f"{kind}.sh"
    script.write_text(run.script)
    done = subprocess.run(["sh", str(script)], capture_output=True, text=True, check=False,
                          env=box.env, timeout=60)
    return done, box.tmp / ".bifrost" / "pv" / f"ota_{kind}"


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX sh")
def test_the_drc_script_runs_end_to_end(box) -> None:
    done, run_dir = run_script(box, "drc")
    assert done.returncode == 0, done.stdout + done.stderr
    state = physver.parse_run_log(done.stdout + "AGRC=0\n")
    assert state.ran and state.stages["strmout"]["status"] == "ok"
    summary = (run_dir / "drc.summary").read_text()
    assert physver.parse_drc(summary)["total"] == 2
    assert '"' + str(run_dir) + '/ota.gds"' in (run_dir / "drc.svrf").read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX sh")
def test_the_lvs_script_runs_end_to_end(box) -> None:
    done, run_dir = run_script(box, "lvs")
    assert done.returncode == 0, done.stdout + done.stderr
    state = physver.parse_run_log(done.stdout + "AGRC=0\n")
    assert state.stages["netlist"]["status"] == "ok" and state.ran
    assert (run_dir / "ota.cdl").read_text().startswith(".SUBCKT")
    assert physver.parse_lvs((run_dir / "lvs.report").read_text())["result"] == "CORRECT"


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX sh")
def test_a_stream_out_that_writes_nothing_stops_the_run(box) -> None:
    (box.tmp / "bin" / "strmout").write_text(f"#!{sys.executable}\nraise SystemExit(2)\n")
    done, run_dir = run_script(box, "drc")
    assert done.returncode == 91
    state = physver.parse_run_log(done.stdout + "AGRC=91\n")
    assert not state.ran and "strmout failed (exit 2)" in state.problems[0]
    assert not (run_dir / "drc.svrf").exists()


# ----------------------------------------------------------------- reports
def test_the_run_log_says_what_happened() -> None:
    state = physver.parse_run_log(
        "AGPV stage=strmout status=ok rc=0\nAGPV stage=calibre status=done rc=4\nAGRC=4\n")
    assert state.finished and not state.ran
    assert any("calibre exited with 4" in p for p in state.problems)
    assert not physver.parse_run_log("AGPV stage=strmout status=ok rc=0\n").finished


def test_drc_counts_each_rule_once_and_ranks_them() -> None:
    summary = textwrap.dedent("""\
        RULECHECK M1.S.1 ...................... TOTAL Result Count = 3   (3)
        RULECHECK PO.W.2 ...................... TOTAL Result Count = 12  (12)
        CELL ota .............................. TOTAL Result Count = 15  (15)
            RULECHECK PO.W.2 .................. TOTAL Result Count = 12  (12)
            RULECHECK M1.S.1 .................. TOTAL Result Count = 3   (3)
        TOTAL DRC Results Generated:     15 (15)
        """)
    out = physver.parse_drc(summary)
    assert out["total"] == 15 and out["rules_violated"] == 2
    assert out["violations"][0] == {"rule": "PO.W.2", "count": 12}


CORRECT = """\
                         OVERALL COMPARISON RESULTS

                         #       ###################       _   _
                        #        #                 #       *   *
                   #   #         #     CORRECT     #         |
                    # #          #                 #       \\___/
                     #           ###################

                         NUMBERS OF OBJECTS
                          Layout     Source         Component Type
                          ------     ------         --------------
 Ports:                     5          5
 Nets:                     12         12
 Instances:                 8          8         MN (4 pins)
"""

INCORRECT = """\
                         OVERALL COMPARISON RESULTS

                      #     #       ###################
                       #   #        #                 #
                        # #         #    INCORRECT    #
                         #          ###################

Error:    Different numbers of nets (see below).

                         NUMBERS OF OBJECTS
                          Layout     Source         Component Type
 Ports:                     5          5
 Nets:                     12         11
 Instances:                 8          8         MN (4 pins)

**************************************************************************
                         INCORRECT OBJECTS
**************************************************************************
                         INCORRECT NETS
DISC#   LAYOUT NAME                     SOURCE NAME
**************************************************************************
1       Net 7                           Net tail
2       Net 9                           Net outn
"""


def test_lvs_correct() -> None:
    out = physver.parse_lvs(CORRECT)
    assert out["result"] == "CORRECT" and out["mismatched_counts"] == []
    assert out["objects"]["nets"] == {"layout": 12, "source": 12}


def test_lvs_incorrect_says_where() -> None:
    out = physver.parse_lvs(INCORRECT, "WARNING: Short circuit on net 7\n")
    assert out["result"] == "INCORRECT" and out["mismatched_counts"] == ["nets"]
    assert out["messages"] == ["Error:    Different numbers of nets (see below)."]
    assert out["discrepancies"] == 2
    assert any("Net tail" in line for line in out["discrepancies_excerpt"])
    assert out["extraction_messages"] == ["WARNING: Short circuit on net 7"]


def test_lvs_without_a_banner_has_no_verdict() -> None:
    assert physver.parse_lvs("nothing here")["result"] == "unknown"


# -------------------------------------------------------------------- tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    calls: dict = {"uploads": {}, "captures": [], "reads": []}
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: calls["uploads"].update({path: data})
                        or {"verified": True})
    monkeypatch.setattr(srv.SESSION.shell, "capture",
                        lambda command, path, **kw: calls["captures"].append(
                            (command, path, kw)))
    srv.calls = calls
    return srv


def test_a_run_needs_confirmation_and_a_workdir(server, monkeypatch) -> None:
    refused = server.drc_run("agent_scratch", "ota", RULES, workdir="/proj/work")
    assert refused.startswith("[") and not server.calls["captures"]
    monkeypatch.setattr(server, "_virtuoso_workdir", lambda: None)
    out = server.drc_run("agent_scratch", "ota", RULES, confirm=True)
    assert out.startswith("[bad_input]") and "workdir" in out


def test_drc_run_puts_the_script_up_and_starts_it(server) -> None:
    out = json.loads(server.drc_run("agent_scratch", "ota", RULES,
                                    workdir="/proj/work", confirm=True))
    assert out["run_dir"].endswith("/pv/agent_scratch_ota_drc")
    assert list(server.calls["uploads"]) == [out["script"]]
    command, log, _ = server.calls["captures"][0]
    assert command == f"sh {out['script']}" and log == out["log"]


def fake_read(server, monkeypatch, *parts):
    text = f"\n{physver.SEP}\n".join(parts)
    monkeypatch.setattr(server.SESSION.shell, "run",
                        lambda command, **kw: SimpleNamespace(stdout=text))


def test_read_drc_waits_for_the_run(server, monkeypatch) -> None:
    fake_read(server, monkeypatch, "AGPV stage=strmout status=ok rc=0", "", "")
    out = json.loads(server.read_drc("~/.bifrost/pv/x"))
    assert out["finished"] is False and "not finished" in out["note"]


def test_read_drc_records_the_verdict(server, monkeypatch) -> None:
    fake_read(server, monkeypatch,
              "AGPV stage=strmout status=ok rc=0\nAGPV stage=calibre status=done rc=0\nAGRC=0",
              "RULECHECK M1.S.1 ..... TOTAL Result Count = 4 (4)\n"
              "TOTAL DRC Results Generated: 4 (4)", "")
    out = json.loads(server.read_drc("~/.bifrost/pv/x", block="lib/ota"))
    assert out["status"] == "fail" and out["recorded"]["tier"] == "layout"
    assert out["headline"].startswith("4 DRC results in 1 rule")
    st = json.loads(server.verification_status("lib/ota"))
    assert st["tiers"]["layout"]["status"] == "fail"
    assert st["tiers"]["layout"]["not_yet_run"] == ["lvs"]


def test_a_deck_that_did_not_compile_is_not_clean(server, monkeypatch) -> None:
    fake_read(server, monkeypatch,
              "AGPV stage=strmout status=ok rc=0\nAGPV stage=calibre status=done rc=1\nAGRC=1",
              "", "ERROR: duplicate specification statement LAYOUT PRIMARY")
    out = json.loads(server.read_drc("~/.bifrost/pv/x"))
    assert out["status"] == "incomplete"
    assert out["calibre_log_errors"] == [
        "ERROR: duplicate specification statement LAYOUT PRIMARY"]


def test_read_lvs(server, monkeypatch) -> None:
    fake_read(server, monkeypatch,
              "AGPV stage=calibre status=done rc=0\nAGRC=0", CORRECT, "", "")
    out = json.loads(server.read_lvs("~/.bifrost/pv/y", block="lib/ota"))
    assert out["status"] == "pass" and out["headline"] == "LVS CORRECT"
    fake_read(server, monkeypatch,
              "AGPV stage=calibre status=done rc=0\nAGRC=0", INCORRECT, "", "")
    out = json.loads(server.read_lvs("~/.bifrost/pv/y"))
    assert out["status"] == "fail" and out["headline"] == "LVS INCORRECT: counts differ for nets"
    assert server.read_lvs("~/x; rm y").startswith("[bad_input]")
