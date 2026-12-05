"""Maestro: the read and run SKILL, the CSV of the Outputs view, the tools.

The CSV and setup listings are written in the shape ADE Assembler exports,
with invented test, output and corner names.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from bifrost_mcp import maestro
from bifrost_mcp.physver import SEP
from bifrost_mcp.skillcheck import check


def test_reading_opens_read_only_and_closes() -> None:
    text = maestro.render_read(lib="agent_scratch", cell="ota_tb", view="maestro",
                               out_path="~/.bifrost/mae/x.txt")
    assert check(text).ok, check(text).render()
    assert 'maeOpenSetup("agent_scratch" "ota_tb" "maestro" ?mode "r")' in text
    assert "maeCloseSession(?session sess ?forceClose t)" in text
    assert "maeRunSimulation" not in text and "maeSaveSetup" not in text
    assert "foreach( t " not in text          # t is SKILL's true, never a variable


@pytest.mark.parametrize("kw", [
    {"lib": "a b"}, {"cell": ""}, {"view": "m\"x"}, {"out_path": "/tmp/a b"},
])
def test_names_that_cannot_be_typed_safely_are_refused(kw) -> None:
    args = {"lib": "l", "cell": "c", "view": "maestro", "out_path": "~/x.txt", **kw}
    with pytest.raises(maestro.MaestroError):
        maestro.render_read(**args)


SETUP = (
    "AGMAE\tstatus=ok\n"
    "TEST\tota_tb:1\n"
    "ANALYSIS\tota_tb:1\tac\n"
    "ANALYSIS\tota_tb:1\tdc\n"
    "OUTPUT\tota_tb:1\tgain_db\n"
    "OUTPUT\tota_tb:1\tugbw\n"
    "MISSING\tcorners\n"
    "VAR\tvdd\t0.9\n"
    "VAR\tibias\t20u\n"
    "AGEND\n"
)


def test_the_setup_reads_back() -> None:
    out = maestro.parse_read(SETUP)
    assert out["opened"] and out["complete"]
    assert out["tests"]["ota_tb:1"] == {"analyses": ["ac", "dc"],
                                        "outputs": ["gain_db", "ugbw"]}
    assert out["variables"] == {"vdd": "0.9", "ibias": "20u"}
    assert out["not_available"] == ["corners"] and "corners" in out["note"]


def test_a_view_that_would_not_open_says_so() -> None:
    out = maestro.parse_read("AGMAE\tstatus=error\tcannot open the view\nAGEND\n")
    assert not out["opened"] and out["error"] == "cannot open the view"


def test_a_run_opens_runs_waits_exports_and_exits_in_that_order() -> None:
    run = maestro.plan_run(lib="agent_scratch", cell="ota_tb", view="maestro",
                           run_dir="~/.bifrost/mae/r1")
    assert check(run.script).ok, check(run.script).render()
    order = ["maeOpenSetup(", "maeRunSimulation(", "maeWaitUntilDone('All)",
             "maeExportOutputView(", "maeCloseSession(", "exit()"]
    positions = [run.script.index(token) for token in order]
    assert positions == sorted(positions)
    assert '?view "Detail"' in run.script
    assert run.command("/proj/work") == (
        "cd /proj/work && virtuoso -nograph -replay ~/.bifrost/mae/r1/run.il "
        "-log ~/.bifrost/mae/r1/virtuoso.log")


def test_the_status_file_names_each_stage() -> None:
    out = maestro.parse_status(
        "AGMAE stage=open status=ok\nAGMAE stage=run status=ok history=Interactive.3\n"
        "AGMAE stage=wait status=ok\nAGMAE stage=export status=error\n"
        "AGMAE stage=end status=ok\n")
    assert out["history"] == "Interactive.3" and out["ended"]
    assert out["failed_stages"] == ["export"]


CSV = """\
Test,Output,Nominal,C0_ss_m40,C1_ff_125,Spec,Weight,Pass/Fail
ota_tb:1,gain_db,52.1,48.3,55.0,> 50,,fail
ota_tb:1,ugbw,120M,95M,140M,> 100M,,fail
ota_tb:1,pm_deg,62,eval err,65,> 60,,
"""


def test_the_outputs_view_reads_back_per_corner() -> None:
    outputs, problems = maestro.parse_csv(CSV)
    assert not problems and [o.name for o in outputs] == ["gain_db", "ugbw", "pm_deg"]
    assert outputs[1].values == {"Nominal": 120e6, "C0_ss_m40": 95e6,
                                 "C1_ff_125": 140e6}
    assert outputs[2].values["C0_ss_m40"] is None
    assert outputs[0].spec == "> 50" and outputs[0].verdict == "fail"


@pytest.mark.parametrize("text, value", [
    ("52.1", 52.1), ("120M", 120e6), ("95.5MHz", 95.5e6), ("5mV", 5e-3),
    ("62.1deg", 62.1), ("1Meg", 1e6), ("-3.2e-3", -3.2e-3), ("eval err", None),
    ("1.5u", 1.5e-6), ("20dB", 20.0),
])
def test_values_as_the_outputs_view_shows_them(text, value) -> None:
    got = maestro.display_value(text)
    assert got == (pytest.approx(value) if value is not None else None)


def test_a_csv_without_outputs_is_a_problem() -> None:
    assert maestro.parse_csv("a,b\n1,2\n")[1] == [
        "the CSV has no header with an Output column"]


def test_the_designers_spec_names_the_corners_outside_it() -> None:
    outputs, _ = maestro.parse_csv(CSV)
    out = maestro.summarise(outputs, {"pm_deg": {"min": 60}, "psrr_db": {"min": 50}})
    pm = next(o for o in out["outputs"] if o["output"] == "pm_deg")
    assert pm["outside_spec"] == [] and pm["no_value"] == ["C0_ss_m40"]
    assert out["missing"] == ["pm_deg", "psrr_db"]
    assert out["failing"] == ["gain_db", "ugbw"] and out["pass"] is False
    gain = next(o for o in out["outputs"] if o["output"] == "gain_db")
    assert gain["min"] == {"value": 48.3, "corner": "C0_ss_m40"}


# -------------------------------------------------------------------- tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    monkeypatch.setattr(srv.SESSION.cfg.safety, "write_libs", ["agent_scratch"])
    calls: dict = {"uploads": {}, "captures": [], "skill": []}
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: calls["uploads"].update({path: data})
                        or {"verified": True})
    monkeypatch.setattr(srv.SESSION.shell, "capture",
                        lambda command, path, **kw: calls["captures"].append(
                            (command, path)))
    monkeypatch.setattr(srv.SESSION.ciw, "run",
                        lambda expr, **kw: calls["skill"].append(expr)
                        or SimpleNamespace(text="t"))
    monkeypatch.setattr(srv.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=SETUP))
    srv.calls = calls
    return srv


def test_maestro_read_loads_the_script_and_reads_the_setup(server) -> None:
    out = json.loads(server.maestro_read("agent_scratch", "ota_tb"))
    assert out["tests"]["ota_tb:1"]["outputs"] == ["gain_db", "ugbw"]
    (path,) = server.calls["uploads"]
    assert server.calls["skill"] == [f'load(simplifyFilename("{path}"))']


def test_maestro_run_only_in_a_scratch_library(server) -> None:
    refused = server.maestro_run("demo_lib", "ota_tb", workdir="/proj/work",
                                 confirm=True)
    assert refused.startswith("[") and "allowlist" in refused
    assert not server.calls["captures"]
    out = json.loads(server.maestro_run("agent_scratch", "ota_tb",
                                        workdir="/proj/work", confirm=True))
    command, log = server.calls["captures"][0]
    assert command.startswith("cd /proj/work && virtuoso -nograph -replay")
    assert log == out["log"]


def fake_read(server, monkeypatch, *parts):
    text = f"\n{SEP}\n".join(parts)
    monkeypatch.setattr(server.SESSION.shell, "run",
                        lambda command, **kw: SimpleNamespace(stdout=text))


STATUS_OK = ("AGMAE stage=open status=ok\nAGMAE stage=run status=ok history=I.1\n"
             "AGMAE stage=wait status=ok\nAGMAE stage=export status=ok\n"
             "AGMAE stage=end status=ok\n")


def test_maestro_results_waits_then_records(server, monkeypatch) -> None:
    fake_read(server, monkeypatch, "", "", "")
    assert json.loads(server.maestro_results("~/.bifrost/mae/r1"))["finished"] is False
    fake_read(server, monkeypatch, "AGRC=0", STATUS_OK, CSV)
    out = json.loads(server.maestro_results(
        "~/.bifrost/mae/r1", {"gain_db": {"min": 50}}, block="agent_scratch/ota"))
    assert out["status"] == "fail" and out["history"] == "I.1"
    assert out["recorded"]["tier"] == "block_in_context"
    assert server.maestro_results("~/.bifrost/mae/r1", {"gain_db": 3}).startswith(
        "[bad_input]")


def test_an_export_that_failed_is_not_a_pass(server, monkeypatch) -> None:
    fake_read(server, monkeypatch, "AGRC=0",
              STATUS_OK.replace("export status=ok", "export status=error"), "")
    out = json.loads(server.maestro_results("~/.bifrost/mae/r1"))
    assert out["status"] == "incomplete" and out["pass"] is False
