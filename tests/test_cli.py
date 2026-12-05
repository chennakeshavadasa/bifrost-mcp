"""The command line: the questions worth asking before an agent is involved."""

from __future__ import annotations

import json

from bifrost_mcp import cli
from bifrost_mcp.config import Config


def test_doctor_reports_the_dependencies(capsys) -> None:
    code = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert code == 0, out
    for required in ("vncdotool", "mcp", "numpy", "skill assets"):
        assert required in out


def test_check_runs_the_static_skill_checks(capsys) -> None:
    """Useful in CI: agent.il cannot run, but it can be checked."""
    code = cli.main(["check"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "procedures" in out and "stripped form: ok" in out


def test_status_reports_a_saved_configuration(tmp_path, capsys) -> None:
    cfg = Config()
    cfg.connection.host, cfg.connection.port = "eda07", 5902
    cfg.set_point("terminal", 1, 2)
    path = cfg.save(tmp_path / "c.json")

    assert cli.main(["--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "eda07::5902" in out and "terminal" in out
    assert "NOT calibrated" in out


def test_profiles_prints_json(tmp_path, capsys) -> None:
    cfg = Config()
    cfg.connection.host = "eda01"
    cfg.save_profile("one")
    path = cfg.save(tmp_path / "c.json")
    assert cli.main(["--config", str(path), "profiles"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["active"] == "one"
    assert "one" in payload["profiles"]


def test_connect_reports_a_failure_rather_than_raising(tmp_path, capsys) -> None:
    cfg = Config()
    path = cfg.save(tmp_path / "c.json")
    code = cli.main(["--config", str(path), "connect",
                     "--host", "127.0.0.1", "--port", "1"])
    assert code == 1
    assert "could not connect" in capsys.readouterr().out


def test_no_arguments_prints_help(capsys) -> None:
    assert cli.main([]) == 0
    assert "bifrost" in capsys.readouterr().out
