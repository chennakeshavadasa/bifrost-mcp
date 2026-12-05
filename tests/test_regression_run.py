"""Measuring baselined blocks again, unattended: run_regressions and bifrost regress.

The overnight run re-runs each baselined bench, waits for it, reads the table
exactly and compares. It reports only what regressed or could not be
measured; a block that held its numbers is counted, not listed, and the CLI
prints nothing at all when nothing regressed.
"""

from __future__ import annotations

import json

import pytest
from bifrost_mcp import regression
from bifrost_mcp.errors import VVError
from bifrost_mcp.journal import Journal

SPEC = {"dc_gain_db": {"min": 50}, "phase_margin_deg": {"min": 55}}
BASE = {"dc_gain_db": 60.0, "phase_margin_deg": 62.0}


def table(**metrics) -> str:
    body = " ".join(f"{k}={v}" for k, v in metrics.items())
    return ("AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal\n"
            f"ROW run=nominal status=ok {body}\nAGEND rows=1\n")


class FakeServer:
    """The design server as run_regressions sees it: OCEAN starts, files appear."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.results: dict[str, str] = {}      # script -> table text it writes
        self.started: list[str] = []
        self.finishes = True

    def run_ocean(self, script, log=None, *, confirm=False):
        assert confirm
        self.started.append(script)
        if script in self.results:
            self.files[script.replace(".ocn", ".txt")] = self.results[script]
        if self.finishes:
            self.files[log] = "...\nAG_OCEAN_DONE\n"

        class Started:
            ok = True
        return Started()

    def read_remote(self, path, *, max_bytes=2_000_000):
        from bifrost_mcp.transport import RemoteRead
        if path not in self.files:
            raise FileNotFoundError(path)
        return RemoteRead(self.files[path].encode(), "sharedfs", 0.0)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv

    fake = FakeServer()
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    monkeypatch.setattr(srv.SESSION, "read_remote", fake.read_remote)
    monkeypatch.setattr(srv.SESSION.skill, "run_ocean", fake.run_ocean)

    def no_schematic(lib, cell, view="schematic"):
        raise VVError("not connected")
    monkeypatch.setattr(srv.SESSION.skill, "get_schematic", no_schematic)
    srv.fake = fake
    return srv


def baseline(lab, block="demo_lib/ota_5t", script="/sim/ota_5t/nominal.ocn", **kw):
    return json.loads(lab.save_baseline(block, BASE, spec=SPEC, script=script,
                                        table=script.replace(".ocn", ".txt"), **kw))


def test_a_baseline_remembers_how_to_measure_it_again(tmp_path) -> None:
    journal = Journal(tmp_path / "j.jsonl")
    regression.record(journal, regression.Baseline(
        "demo_lib/ota_5t", "golden", BASE, script="/s/a.ocn", table="/s/a.txt"))
    (b,) = regression.baselines_from_journal(journal)
    assert b.rerunnable and (b.script, b.table) == ("/s/a.ocn", "/s/a.txt")


def test_the_latest_baseline_of_each_block_is_the_one_compared(tmp_path) -> None:
    older = regression.Baseline("a/x", "golden", {"g": 1.0})
    newer = regression.Baseline("a/x", "golden", {"g": 2.0})
    other = regression.Baseline("a/y", "golden", {"g": 3.0})
    assert regression.current([older, other, newer]) == [newer, other]


def test_it_needs_the_designers_word(lab) -> None:
    out = lab.run_regressions()
    assert out.startswith("[policy") and "confirm=true" in out


def test_a_block_that_held_its_numbers_is_counted_not_listed(lab) -> None:
    assert baseline(lab)["rerunnable"] is True
    lab.fake.results["/sim/ota_5t/nominal.ocn"] = table(dc_gain_db=60.01, phase_margin_deg=62.0)
    out = json.loads(lab.run_regressions(confirm=True, poll_s=0))
    assert out["quiet"] is True and out["held"] == 1
    assert out["regressed"] == [] and out["could_not_run"] == []
    assert lab.fake.started == ["/sim/ota_5t/nominal.ocn"]


def test_margin_spent_inside_spec_is_reported(lab) -> None:
    baseline(lab)
    lab.fake.results["/sim/ota_5t/nominal.ocn"] = table(dc_gain_db=60.0, phase_margin_deg=56.0)
    out = json.loads(lab.run_regressions(confirm=True, poll_s=0))
    assert out["quiet"] is False
    (r,) = out["regressed"]
    assert r["block"] == "demo_lib/ota_5t" and "phase_margin_deg" in r["verdict"]


def test_a_bench_that_never_finishes_is_not_a_pass(lab) -> None:
    baseline(lab)
    lab.fake.finishes = False
    out = json.loads(lab.run_regressions(confirm=True, timeout_s=0, poll_s=0))
    assert out["quiet"] is False and out["held"] == 0
    assert "did not finish" in out["could_not_run"][0]["why"]


def test_a_table_with_no_completed_row_is_not_a_pass(lab) -> None:
    baseline(lab)
    lab.fake.results["/sim/ota_5t/nominal.ocn"] = (
        "AGRES v=1 bench=b\nROW run=nominal status=error\nAGEND rows=1\n")
    out = json.loads(lab.run_regressions(confirm=True, poll_s=0))
    assert "no completed row" in out["could_not_run"][0]["why"]


def test_a_baseline_without_a_script_is_listed_as_not_rerunnable(lab) -> None:
    lab.save_baseline("demo_lib/bias", BASE, spec=SPEC)
    out = json.loads(lab.run_regressions(confirm=True, poll_s=0))
    assert out["quiet"] is True and out["not_rerunnable"] == ["demo_lib/bias (golden)"]
    assert lab.fake.started == []


# ------------------------------------------------------------ bifrost regress
def _cli(monkeypatch, payload=None, fail=None):
    from bifrost_mcp import cli, server
    monkeypatch.setattr(server, "vnc_connect", lambda: "{}")

    def fake_run(**kw):
        if fail:
            raise fail
        assert kw["confirm"] is True
        return json.dumps(payload)
    monkeypatch.setattr(server, "run_regressions", fake_run)
    monkeypatch.setattr(server.SESSION.link, "close", lambda: None)
    return cli


def test_the_overnight_command_is_silent_when_nothing_regressed(monkeypatch, capsys) -> None:
    cli = _cli(monkeypatch, {"quiet": True, "held": 3})
    assert cli.main(["regress"]) == 0
    assert capsys.readouterr().out == ""


def test_the_overnight_command_reports_and_fails_on_a_regression(monkeypatch, capsys) -> None:
    cli = _cli(monkeypatch, {
        "quiet": False, "headline": "1 block(s) regressed",
        "regressed": [{"block": "demo_lib/ota_5t", "baseline": "golden",
                       "verdict": "1 metric(s) regressed. Worst: phase_margin_deg"}],
        "could_not_run": [{"block": "demo_lib/ldo (golden)", "why": "no completed row"}]})
    assert cli.main(["regress"]) == 1
    out = capsys.readouterr().out
    assert "demo_lib/ota_5t" in out and "phase_margin_deg" in out and "demo_lib/ldo" in out


def test_the_overnight_command_says_when_it_could_not_start(monkeypatch, capsys) -> None:
    cli = _cli(monkeypatch, fail=VVError("no VNC password"))
    assert cli.main(["regress"]) == 2
    assert "could not run" in capsys.readouterr().out
