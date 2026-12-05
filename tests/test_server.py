"""The MCP surface and the session glue."""

from __future__ import annotations

import asyncio

import pytest
from conftest import calibration_cells, render_cells
from PIL import Image

from bifrost_mcp import colorchan as cc
from bifrost_mcp.errors import CalibrationMissing, VVError
from bifrost_mcp.instructions import INSTRUCTIONS
from bifrost_mcp.session import ScreenshotInfo, Session, _find_checkerboard


@pytest.fixture(scope="module")
def tools():
    from bifrost_mcp import server

    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}


def test_the_tools_the_handoff_asked_for_are_present(tools) -> None:
    required = {
        "vnc_connect", "vnc_reconnect", "vnc_screenshot", "vnc_click",
        "vnc_type", "vnc_key", "set_point", "set_region", "terminal_upload",
        "skill_bootstrap", "skill_run", "skill_page", "list_libs", "list_cells",
        "get_schematic", "get_instance", "copy_cell", "set_param",
        "check_and_save", "cat_file", "run_ocean", "stop",
    }
    assert required <= set(tools), required - set(tools)


def test_every_tool_explains_itself(tools) -> None:
    for name, tool in tools.items():
        assert tool.description, f"{name} has no description"
        assert len(tool.description) > 30, f"{name}'s description is too thin"


def test_mutating_tools_require_confirmation(tools) -> None:
    for name in ("set_param", "check_and_save", "copy_cell", "run_ocean",
                 "set_write_libs"):
        schema = tools[name].inputSchema["properties"]
        assert "confirm" in schema, f"{name} should take confirm"


def test_errors_come_back_as_advice_not_tracebacks() -> None:
    from bifrost_mcp.server import guarded

    @guarded
    def boom():
        raise CalibrationMissing("no point named 'ciw_input'")

    out = boom()
    assert out.startswith("[calibration_missing]")
    assert "Hint:" in out and "set_point" in out


def test_unexpected_errors_are_still_reported_usefully() -> None:
    from bifrost_mcp.server import guarded

    @guarded
    def boom():
        raise ZeroDivisionError("nope")

    assert boom().startswith("[internal_error] ZeroDivisionError")


def test_instructions_cover_the_things_that_bite() -> None:
    for topic in ("OCR", "allowlist", "confirm", "stop()", "status()",
                  "space=\"image\"", "agent_scratch"):
        assert topic in INSTRUCTIONS, f"the operating guide never mentions {topic}"
    assert "ag_ping" in INSTRUCTIONS


# -- session helpers --------------------------------------------------------
def test_image_coordinates_are_converted_back_to_screen_space() -> None:
    """An agent reading a scaled screenshot must not click the wrong window."""
    session = Session.__new__(Session)
    session.last_screenshot = ScreenshotInfo(scale=0.5, full_size=(2560, 1600),
                                             image_size=(1280, 800))
    assert session.to_screen(640, 400, "image") == (1280, 800)
    assert session.to_screen(640, 400, "screen") == (640, 400)


def test_image_coordinates_need_a_screenshot_first() -> None:
    session = Session.__new__(Session)
    session.last_screenshot = ScreenshotInfo(scale=0.0)
    with pytest.raises(CalibrationMissing):
        session.to_screen(10, 10, "image")


def test_an_unknown_coordinate_space_is_refused() -> None:
    session = Session.__new__(Session)
    session.last_screenshot = ScreenshotInfo()
    with pytest.raises(VVError, match="space must be"):
        session.to_screen(1, 1, "pixels")


def test_the_pixel_window_is_found_by_its_checkerboard() -> None:
    """The band found is the checkerboard: full width, the top eight rows.

    The rest of the calibration frame is the palette ramp, which is not red or
    green, so the detected band stops at row 8. locate_pixel_window extends it
    using the cell pitch -- see the next test.
    """
    screen = Image.new("RGB", (1280, 800), (24, 24, 32))
    window = render_cells(calibration_cells(100, 30), cc.DEFAULT_XTERM_PALETTE,
                          cell_w=6, cell_h=12, origin=(0, 0), pad=(0, 0))
    screen.paste(window, (140, 60))
    box = _find_checkerboard(screen)
    assert box is not None
    x, y, w, h = box
    assert abs(x - 140) <= 8 and abs(y - 60) <= 14
    assert abs(w - window.width) <= 12
    assert abs(h - 8 * 12) <= 14, "the band is the checkerboard, not the window"


def test_the_full_grid_height_is_derived_from_the_band() -> None:
    """A region covering only the checkerboard would strand every later read."""
    screen = Image.new("RGB", (1280, 800), (24, 24, 32))
    data_rows = 30
    window = render_cells(calibration_cells(100, data_rows), cc.DEFAULT_XTERM_PALETTE,
                          cell_w=6, cell_h=12, origin=(0, 0), pad=(0, 0))
    screen.paste(window, (140, 60))
    _, _, _, band_h = _find_checkerboard(screen)
    derived = round(data_rows * (band_h / 8.0))
    assert abs(derived - window.height) <= 20


def test_a_desktop_with_no_checkerboard_reports_nothing() -> None:
    screen = Image.new("RGB", (1280, 800), (10, 10, 10))
    assert _find_checkerboard(screen) is None


def test_scattered_red_and_green_do_not_look_like_a_window() -> None:
    """A colourful schematic must not be mistaken for the pixel window."""
    screen = Image.new("RGB", (1280, 800), (10, 10, 10))
    pixels = screen.load()
    import random

    rng = random.Random(3)
    for _ in range(9000):
        x, y = rng.randrange(1280), rng.randrange(800)
        pixels[x, y] = cc.DEFAULT_XTERM_PALETTE[1 + rng.randrange(2)]
    assert _find_checkerboard(screen) is None


# -- first-run ordering -----------------------------------------------------
def test_px_geometry_hint_parses_and_falls_back() -> None:
    from bifrost_mcp.config import Config

    session = Session.__new__(Session)
    session.cfg = Config()
    assert session.px_geometry_hint() == (200, 52)
    session.cfg.remote.px_geometry = "240x60+10+10"
    assert session.px_geometry_hint() == (240, 60)
    for rubbish in ("", "nonsense", "x", "200x"):
        session.cfg.remote.px_geometry = rubbish
        assert session.px_geometry_hint() == (200, 52)


def test_locating_does_not_type_before_the_point_is_known() -> None:
    """On a first run there is nowhere to send a repaint command to.

    skill_bootstrap starts AGENT_PX already painting its calibration frame
    precisely so this step can be a pure screenshot. Trying to type first would
    need the coordinates that this call exists to discover.
    """
    import inspect

    source = inspect.getsource(Session.locate_pixel_window)
    assert 'repaint = "pixel" in self.cfg.points' in source
    assert "if repaint:" in source


def test_bootstrap_starts_the_window_already_calibrating() -> None:
    import inspect

    source = inspect.getsource(Session.bootstrap)
    assert "ag_px.sh" in source and "cal " in source
    assert "-T AGENT_PX" in source


# -- improvements taken from virtuoso-bridge-lite ---------------------------
def test_the_ciw_is_verified_before_anything_is_loaded(tools) -> None:
    """SKILL typed into a text editor lands in someone's file.

    virtuoso-bridge-lite refuses to bootstrap against a window it has not
    confirmed is a CIW; over VNC, where the only evidence about a window is
    what it looks like, that matters more, not less.
    """
    assert "verify_ciw" in tools
    assert "force" in tools["load_skill"].inputSchema["properties"]
    import inspect

    source = inspect.getsource(Session.load_skill)
    assert "verify_ciw" in source and "refusing to type a load()" in source


def test_the_probe_is_harmless_wherever_it_lands() -> None:
    import inspect

    source = inspect.getsource(Session.verify_ciw)
    assert "errset(" in source, "a bare probe could drop the CIW into a debugger"
    assert "/tmp/ag_ciw_" in source
    from bifrost_mcp import keymap

    probe = ('errset(let( (p) p = outfile("/tmp/ag_ciw_abc123.txt" "w") '
             'fprintf(p "AGCIW abc123") close(p) t) nil)')
    keymap.check_text(probe)                 # must be typeable over RFB
    assert "\n" not in probe                 # the CIW evaluates on Return


def test_writes_report_their_verification(tools) -> None:
    assert "readback" in tools["set_param"].inputSchema["properties"]
    import inspect

    from bifrost_mcp.ciw import SkillApi

    assert "_verify_write" in inspect.getsource(SkillApi.set_param)
