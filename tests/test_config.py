"""Configuration: round trips, atomic writes, and what must never be stored."""

from __future__ import annotations

import json

import pytest

from bifrost_mcp.config import Config, Point, Region, env_password
from bifrost_mcp.errors import CalibrationMissing


def test_round_trip_preserves_everything(tmp_path) -> None:
    cfg = Config()
    cfg.set_point("ciw_input", 640, 980)
    cfg.set_region("pixel", 0, 0, 1200, 624)
    cfg.safety.write_libs = ["scratch_a", "scratch_b"]
    cfg.pixel_channel.palette = [[1, 2, 3]] * 16
    cfg.pixel_channel.cell_w = 6.25
    cfg.connection.park = Point(5, 7)
    path = cfg.save(tmp_path / "c.json")

    again = Config.load(path)
    assert again.point("ciw_input").as_tuple() == (640, 980)
    assert again.region("pixel").as_box() == (0, 0, 1200, 624)
    assert again.safety.write_libs == ["scratch_a", "scratch_b"]
    assert again.pixel_channel.cell_w == 6.25
    assert again.connection.park.as_tuple() == (5, 7)
    assert len(again.pixel_channel.palette) == 16


def test_every_section_survives_a_restart(tmp_path) -> None:
    """A declared PDK root has to outlive the process that declared it."""
    cfg = Config()
    cfg.pdk.roots = ["/tools/kits/foundry"]
    cfg.ssh.host, cfg.ssh.port = "eda1", 2222
    cfg.sharedfs.enabled = False
    cfg.clipboard.timeout_s = 3.0
    cfg.sos.command = "soscmd"
    cfg.mirror.trust_s = 4.0
    cfg.transactions.one_trip = False
    again = Config.load(cfg.save(tmp_path / "c.json"))
    assert again.pdk.roots == ["/tools/kits/foundry"]
    assert (again.ssh.host, again.ssh.port) == ("eda1", 2222)
    assert again.sharedfs.enabled is False
    assert again.clipboard.timeout_s == 3.0
    assert again.sos.command == "soscmd"
    assert again.mirror.trust_s == 4.0
    assert again.transactions.one_trip is False
    # and nothing save() writes is left behind by load()
    assert again.to_dict() == cfg.to_dict()


def test_the_password_is_never_written(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("VNC_PASSWORD", "hunter2")
    cfg = Config()
    path = cfg.save(tmp_path / "c.json")
    assert "hunter2" not in path.read_text()
    assert "password" not in path.read_text().lower()
    assert env_password() == "hunter2"


def test_missing_calibration_names_what_exists(tmp_path) -> None:
    cfg = Config()
    cfg.set_point("terminal", 1, 2)
    with pytest.raises(CalibrationMissing, match="terminal"):
        cfg.point("ciw_input")
    with pytest.raises(CalibrationMissing, match="none"):
        cfg.region("pixel")


def test_a_zero_sized_region_is_refused() -> None:
    cfg = Config()
    with pytest.raises(ValueError):
        cfg.set_region("pixel", 0, 0, 0, 100)


def test_saving_is_atomic(tmp_path) -> None:
    """A crash mid-save must not strand the next session without calibration."""
    cfg = Config()
    cfg.set_point("terminal", 3, 4)
    path = cfg.save(tmp_path / "c.json")
    original = path.read_text()

    broken = Config()
    broken.set_point("terminal", 9, 9)

    def explode(*args, **kwargs):
        raise OSError("disk full")

    import json as json_mod

    real_dumps = json_mod.dumps
    json_mod.dumps = explode
    try:
        with pytest.raises(OSError):
            broken.save(path)
    finally:
        json_mod.dumps = real_dumps

    assert path.read_text() == original
    assert list(tmp_path.glob(".config-*")) == []      # no temp files left behind


def test_unknown_keys_in_a_hand_edited_file_are_ignored(tmp_path) -> None:
    path = tmp_path / "c.json"
    path.write_text(json.dumps({
        "connection": {"host": "eda01", "port": 5903, "nonsense": 1},
        "points": {"terminal": {"x": 10, "y": 20}},
        "something_new": True,
    }))
    cfg = Config.load(path)
    assert cfg.connection.host == "eda01"
    assert cfg.connection.port == 5903
    assert cfg.point("terminal").as_tuple() == (10, 20)


def test_region_contains() -> None:
    region = Region(10, 20, 100, 50)
    assert region.contains(10, 20) and region.contains(109, 69)
    assert not region.contains(110, 40) and not region.contains(9, 40)
