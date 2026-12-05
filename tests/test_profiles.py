"""Machine profiles: one calibration per desktop, switchable."""

from __future__ import annotations

import pytest

from bifrost_mcp.config import Config
from bifrost_mcp.errors import CalibrationMissing


def machine(host: str, port: int, x: int) -> Config:
    cfg = Config()
    cfg.connection.host, cfg.connection.port = host, port
    cfg.set_point("terminal", x, 700)
    cfg.set_point("ciw_input", x, 900)
    cfg.set_region("pixel", 0, 0, 1200, 624)
    cfg.pixel_channel.palette = [[1, 2, 3]] * 16
    cfg.pixel_channel.cell_w, cfg.pixel_channel.cols = 6.0, 200
    cfg.safety.write_libs = [f"scratch_{host}"]
    return cfg


def test_a_profile_captures_a_whole_machine_setup() -> None:
    cfg = machine("eda01", 5901, 300)
    out = cfg.save_profile("eda01")
    assert out["host"] == "eda01::5901"
    assert sorted(out["points"]) == ["ciw_input", "terminal"]
    assert cfg.active_profile == "eda01"


def test_switching_profiles_swaps_the_whole_calibration() -> None:
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("eda01")
    # re-calibrate for a second machine with a different layout
    cfg.connection.host, cfg.connection.port = "eda02", 5903
    cfg.set_point("terminal", 900, 400)
    cfg.safety.write_libs = ["scratch_eda02"]
    cfg.save_profile("eda02")

    back = cfg.use_profile("eda01")
    assert back["host"] == "eda01::5901"
    assert cfg.connection.port == 5901
    assert cfg.point("terminal").as_tuple() == (300, 700)
    assert cfg.safety.write_libs == ["scratch_eda01"]

    cfg.use_profile("eda02")
    assert cfg.point("terminal").as_tuple() == (900, 400)
    assert cfg.safety.write_libs == ["scratch_eda02"]


def test_an_unknown_profile_lists_the_known_ones() -> None:
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("eda01")
    with pytest.raises(CalibrationMissing, match="eda01"):
        cfg.use_profile("nope")


def test_profiles_survive_a_save_and_load(tmp_path) -> None:
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("eda01")
    cfg.connection.host = "eda02"
    cfg.save_profile("eda02")
    path = cfg.save(tmp_path / "c.json")

    again = Config.load(path)
    assert sorted(again.profiles) == ["eda01", "eda02"]
    assert again.active_profile == "eda02"
    again.use_profile("eda01")
    assert again.connection.host == "eda01"


def test_deleting_a_profile_clears_it_as_active() -> None:
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("eda01")
    out = cfg.delete_profile("eda01")
    assert out["remaining"] == []
    assert cfg.active_profile == ""
    with pytest.raises(CalibrationMissing):
        cfg.delete_profile("eda01")


def test_the_listing_says_which_are_calibrated() -> None:
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("calibrated")
    cfg.pixel_channel.palette = []
    cfg.save_profile("fresh")
    listing = cfg.list_profiles()
    assert listing["profiles"]["calibrated"]["calibrated"] is True
    assert listing["profiles"]["fresh"]["calibrated"] is False
    assert listing["active"] == "fresh"


def test_the_password_never_lands_in_a_profile(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("VNC_PASSWORD", "hunter2")
    cfg = machine("eda01", 5901, 300)
    cfg.save_profile("eda01")
    assert "hunter2" not in cfg.save(tmp_path / "c.json").read_text()
