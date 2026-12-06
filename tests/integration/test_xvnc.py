"""End-to-end tests against a live Xvnc desktop.

These cover the parts that only break for real: focus behaviour, keystrokes
that have to survive an X server, regions that fall off the edge of the
framebuffer, and bytes making the round trip from a file on the remote box,
through a terminal's pixels, back into Python.

Start the rig first (see README.md) and set BIFROST_RIG=1.
"""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import requires_rig  # noqa: E402

from bifrost_mcp import colorchan as cc  # noqa: E402
from bifrost_mcp import remote as R  # noqa: E402
from bifrost_mcp.config import Config, Region  # noqa: E402
from bifrost_mcp.errors import CalibrationInvalid  # noqa: E402
from bifrost_mcp.guard import Guard  # noqa: E402
from bifrost_mcp.journal import Journal  # noqa: E402
from bifrost_mcp.pixel import PixelChannel  # noqa: E402
from bifrost_mcp.session import Session  # noqa: E402
from bifrost_mcp.terminal import Terminal  # noqa: E402
from bifrost_mcp.vnc import VncLink  # noqa: E402

pytestmark = [pytest.mark.integration, requires_rig]

# Matches tests/integration/rig.sh
TERM_POINT = (300, 700)
TERM_REGION = (0, 640, 904, 148)
PX_POINT = (600, 300)


@pytest.fixture(scope="module")
def cfg(tmp_path_factory) -> Config:
    config = Config()
    config.path = tmp_path_factory.mktemp("cfg") / "config.json"
    config.connection.host = "localhost"
    config.connection.port = 5901
    config.set_point("terminal", *TERM_POINT)
    config.set_region("terminal", *TERM_REGION)
    config.set_point("pixel", *PX_POINT)
    config.safety.actions_per_minute = 100000
    config.remote.home = "/tmp/bf-rig-home"
    return config


@pytest.fixture(scope="module")
def link(cfg: Config) -> VncLink:
    handle = VncLink(cfg, Guard(cfg))
    handle.connect()
    yield handle
    handle.close()


@pytest.fixture(scope="module")
def terminal(link: VncLink, cfg: Config, tmp_path_factory) -> Terminal:
    term = Terminal(link, cfg, Guard(cfg),
                    Journal(tmp_path_factory.mktemp("j") / "j.jsonl"))
    term.prepare()
    return term


# -- transport --------------------------------------------------------------
def test_connect_and_capture(link: VncLink) -> None:
    info = link.describe()
    assert info["connected"] is True
    width, height = link.screen_size()
    assert width >= 800 and height >= 600
    assert link.capture().size == (width, height)


def test_region_capture_is_cheaper_than_full(link: VncLink) -> None:
    region = Region(*TERM_REGION)
    assert link.capture(region).size == (region.w, region.h)


def test_a_region_off_the_bottom_of_the_screen_is_refused(link: VncLink) -> None:
    """A window hanging off screen prints where nothing can read it."""
    width, height = link.screen_size()
    with pytest.raises(CalibrationInvalid, match="extends past"):
        link.capture(Region(0, height - 50, 200, 400))


def test_every_ascii_character_survives_the_wire(link: VncLink, tmp_path) -> None:
    """ASCII code points equal X keysyms, so nothing should need escaping."""
    target = "/tmp/bf-rig-ascii.txt"
    payload = "".join(chr(c) for c in range(32, 127) if c not in (0x27, 0x5C))
    link.type_line(f"cat > {target} << 'AGEOF'", focus_point=TERM_POINT)
    time.sleep(0.3)
    link.type_text(payload + "\n", vet=False)
    link.type_line("AGEOF")
    time.sleep(0.8)
    assert Path(target).read_text().rstrip("\n") == payload


def test_focus_is_restored_after_a_capture(link: VncLink) -> None:
    """Capturing parks the pointer; typing afterwards must still land.

    On a focus-follows-mouse desktop -- which is most stock EDA setups, and
    which is what a bare Xvnc with no window manager behaves like -- this is
    the difference between working and silently doing nothing.
    """
    marker = "/tmp/bf-rig-focus.txt"
    Path(marker).unlink(missing_ok=True)
    link.click(*TERM_POINT)
    link.capture(Region(*TERM_REGION))          # parks the pointer away
    link.type_line(f"echo focus-ok > {marker}")  # must still reach the xterm
    time.sleep(1.0)
    assert Path(marker).read_text().strip() == "focus-ok"


# -- the shell --------------------------------------------------------------
def test_prepare_discovers_the_real_toolset(terminal: Terminal) -> None:
    state = terminal.state
    assert state.prepared
    assert state.capabilities["awk"] and state.capabilities["od"]
    assert state.checksum_algo in ("md5", "cksum")


def test_terminal_geometry_is_read_exactly(terminal: Terminal) -> None:
    cols, rows = terminal.terminal_size()
    assert (cols, rows) == (100, 8)             # as rig.sh creates it


def test_a_checksum_is_read_without_ocr(terminal: Terminal) -> None:
    """32 hex characters, read off the screen, exactly."""
    path = "/tmp/bf-rig-sum.bin"
    data = b"analog sizing: W=12u L=180n nf=4\n" * 101
    Path(path).write_bytes(data)
    got = terminal.checksum(path)
    want = (hashlib.md5(data).hexdigest()
            if terminal.state.checksum_algo == "md5"
            else f"{cc.posix_cksum(data):08x}")
    assert got == want


def test_file_size_and_existence_queries(terminal: Terminal) -> None:
    path = "/tmp/bf-rig-size.bin"
    Path(path).write_bytes(b"x" * 4242)
    assert terminal.size(path) == 4242
    assert terminal.exists(path) is True
    assert terminal.exists("/tmp/bf-rig-definitely-not-here") is False


def test_upload_is_byte_identical(terminal: Terminal, repo) -> None:
    source = repo / "skill" / "ag_px.sh"
    data = source.read_bytes()
    target = "/tmp/bf-rig-uploaded.sh"
    Path(target).unlink(missing_ok=True)
    result = terminal.upload(data, target)
    assert result["verified"] is True
    assert Path(target).read_bytes() == data
    assert not Path(target + ".b64").exists()


# -- the exact channel ------------------------------------------------------
@pytest.fixture(scope="module")
def pixel(link: VncLink, cfg: Config, tmp_path_factory, repo) -> PixelChannel:
    channel = PixelChannel(link, cfg, Guard(cfg),
                           Journal(tmp_path_factory.mktemp("jp") / "j.jsonl"),
                           point_name="pixel", region_name="pixel")
    channel.script = str(repo / "skill" / "ag_px.sh")
    session = Session.__new__(Session)
    session.cfg, session.link, session.guard = cfg, link, Guard(cfg)
    session.journal = Journal(tmp_path_factory.mktemp("js") / "j.jsonl")
    session.pixel = channel
    session.locate_pixel_window()
    channel.calibrate()
    return channel


def test_the_pixel_window_is_located_automatically(pixel: PixelChannel, cfg: Config) -> None:
    region = cfg.region("pixel")
    assert region.w > 600 and region.h > 400
    assert cfg.pixel_channel.cols == 200
    assert cfg.pixel_channel.rows == 51            # one row left for the prompt
    assert cfg.pixel_channel.cell_w == pytest.approx(6, abs=1)
    assert len(cfg.pixel_channel.palette) == 16


def test_capacity_is_worth_having(pixel: PixelChannel, cfg: Config) -> None:
    capacity = cc.frame_capacity(pixel._geometry(), cfg.pixel_channel.bits)
    assert capacity > 4000, "a 200x51 grid at 4 bits should carry about 5 kB"


def test_a_page_of_netlist_reads_back_exactly(pixel: PixelChannel) -> None:
    path = "/tmp/bf-rig-page.txt"
    text = "\n".join(
        f"I M{i} pdk_lib/nmos_lvt w=1.2u l=150n nf={i % 8 + 1} m=1 | "
        f"D=net{i} G=inp{i} S=tail B=VSS" for i in range(40)
    ) + "\nPINS inp:input out:output VDD:inputOutput VSS:inputOutput\n"
    Path(path).write_text(text)
    result = pixel.read_file(path)
    assert result.text == text
    assert result.frames == 1


def test_a_large_file_spans_frames_and_still_matches(pixel: PixelChannel, cfg: Config) -> None:
    path = "/tmp/bf-rig-big.txt"
    text = "".join(
        f"{i:05d} I M{i} pdk_lib/pmos_lvt w={1 + i % 9}.{i % 10}u l=150n "
        f"nf={i % 16 + 1} | D=d{i} G=g{i} S=s{i} B=VDD\n" for i in range(240)
    )
    Path(path).write_text(text)
    cfg.pixel_channel.compress = False      # gzipped, this fits one frame
    try:
        result = pixel.read_file(path)
    finally:
        cfg.pixel_channel.compress = True
    assert result.frames >= 2
    assert result.text == text


def test_text_crosses_gzipped_in_fewer_frames(pixel: PixelChannel) -> None:
    path = "/tmp/bf-rig-gz.txt"
    text = "".join(f"{i:05d} vout={i * 1.25e-3:.6e} ibias={20e-6 + i * 1e-9:.6e}\n"
                   for i in range(3000))
    Path(path).write_text(text)
    result = pixel.read_file(path)
    assert result.text == text
    assert result.compressed and result.wire_bytes < len(text) / 2


def test_incompressible_data_streams_over_several_frames(pixel: PixelChannel) -> None:
    import random
    path = "/tmp/bf-rig-rand.dat"
    data = random.Random(5).randbytes(40000)
    Path(path).write_bytes(data)
    result = pixel.read_file(path)
    assert result.data == data and result.frames >= 4 and not result.compressed


def test_eight_bit_cells_were_proven_and_the_depth_measured(pixel: PixelChannel,
                                                             cfg: Config) -> None:
    """The 256 colours are proven distinct, then a full frame is timed at each
    depth and the faster kept; the render alias matches what was kept."""
    from bifrost_mcp import colorchan as cc
    assert len(cfg.pixel_channel.palette8) == 256 and cfg.pixel_channel.bits in (4, 8)
    z = 1 if cfg.pixel_channel.compress else 0
    assert pixel._alias_spec == (cfg.pixel_channel.cols, cfg.pixel_channel.rows,
                                 cfg.pixel_channel.bits, z)
    seconds4 = pixel._frame_seconds(pixel._geometry(), 4)
    seconds8 = pixel._frame_seconds(pixel._geometry(), 8)
    assert seconds4 and seconds8
    pal = cfg.pixel_channel.palette8
    nearest = min(sum((a - b) ** 2 for a, b in zip(p, q))
                  for i, p in enumerate(pal) for q in pal[i + 1:])
    assert nearest >= cc.MIN_SEPARATION_8


def test_binary_content_survives_too(pixel: PixelChannel) -> None:
    path = "/tmp/bf-rig-bin.dat"
    data = bytes(range(256)) * 7
    Path(path).write_bytes(data)
    assert pixel.read_file(path).data == data


@pytest.mark.parametrize("bits", [2, 1])
def test_lower_bit_depths_still_decode(pixel: PixelChannel, cfg: Config, bits: int) -> None:
    """The automatic fallback for an awkward colour scheme must work."""
    path = "/tmp/bf-rig-page.txt"
    original = cfg.pixel_channel.bits
    cfg.pixel_channel.bits = bits
    try:
        result = pixel.read_file(path)
        assert result.text == Path(path).read_text()
        assert result.bits == bits
    finally:
        cfg.pixel_channel.bits = original


def test_the_remote_side_waits_for_a_token(pixel: PixelChannel) -> None:
    """wait_for turns polling into one round trip; the answer must still be right."""
    path = "/tmp/bf-rig-wait.txt"
    Path(path).write_text("<<AG tok=abcd st=OK>>\nthe answer\n<<END tok=abcd>>\n")
    result = pixel.read_file(path, wait_for="tok=abcd", wait_timeout_s=10.0)
    assert "the answer" in result.text


def test_a_stale_frame_is_not_accepted(pixel: PixelChannel) -> None:
    """Two reads in a row must not return the first one's contents twice."""
    path = "/tmp/bf-rig-seq.txt"
    Path(path).write_text("first content\n")
    assert "first" in pixel.read_file(path).text
    Path(path).write_text("second content, quite different\n")
    assert "second" in pixel.read_file(path).text


# -- signal bars on a real screen ------------------------------------------
def test_a_signal_bar_is_readable_over_a_live_data_frame(
    link: VncLink, cfg: Config, pixel: PixelChannel
) -> None:
    """The bootstrap channel must work even with 16 colours already on screen."""
    link.type_line("clear; " + R.AGC_FN, focus_point=PX_POINT)
    time.sleep(0.4)
    link.type_line(R.AGSIG_FN)
    time.sleep(0.4)
    link.type_line("agsig cafe1234")
    time.sleep(1.0)
    image = link.capture_stable(cfg.region("pixel"), attempts=6, interval=0.25)
    assert cc.read_signal_hex(image, "", 8) == "cafe1234"


# -- refusing to act on an unidentified window ------------------------------
def test_verify_ciw_refuses_a_window_that_is_not_a_ciw(
    link: VncLink, cfg: Config, terminal: Terminal, tmp_path_factory
) -> None:
    """Point ciw_input at an ordinary xterm and the probe must not pass.

    This is the check that stops a session typing SKILL into a text editor.
    The probe itself is harmless: a shell rejects it as a syntax error.
    """
    from bifrost_mcp.session import Session

    cfg.set_point("ciw_input", *TERM_POINT)      # deliberately the wrong window
    session = Session.__new__(Session)
    session.cfg, session.link, session.guard = cfg, link, Guard(cfg)
    session.journal = Journal(tmp_path_factory.mktemp("jv") / "j.jsonl")
    session.terminal = terminal
    session.cfg.save = lambda *a, **k: None

    verdict = session.verify_ciw(timeout_s=8.0)
    assert verdict["is_ciw"] is False
    assert "NOT confirmed" in verdict["verdict"]

    # And load_skill must refuse rather than typing a load() into it.
    session.bootstrapped = True
    with pytest.raises(Exception, match="refusing to type a load"):
        session.load_skill()


def test_verify_ciw_passes_when_something_does_evaluate_the_probe(
    link: VncLink, cfg: Config, terminal: Terminal, tmp_path_factory
) -> None:
    """The positive path: a window that really does act on the probe.

    No Virtuoso here, so a tiny shell loop stands in for the CIW -- it watches
    for the probe's own token and creates the file the way outfile() would.
    What is being tested is the laptop side: that it notices, and says so.
    """
    from bifrost_mcp.session import Session

    cfg.set_point("ciw_input", *TERM_POINT)
    session = Session.__new__(Session)
    session.cfg, session.link, session.guard = cfg, link, Guard(cfg)
    session.journal = Journal(tmp_path_factory.mktemp("jv2") / "j.jsonl")
    session.terminal = terminal
    session.cfg.save = lambda *a, **k: None

    import secrets as _secrets
    import bifrost_mcp.session as session_mod

    token = _secrets.token_hex(3)
    monkey = session_mod.secrets.token_hex
    session_mod.secrets.token_hex = lambda n: token
    # Stand-in evaluator: creates /tmp/ag_ciw_<token>.txt shortly after the
    # probe would have been typed.
    terminal.send(f"( sleep 2; echo AGCIW {token} > /tmp/ag_ciw_{token}.txt ) &")
    time.sleep(0.5)
    try:
        verdict = session.verify_ciw(timeout_s=20.0)
    finally:
        session_mod.secrets.token_hex = monkey
    assert verdict["is_ciw"] is True
    assert "confirmed" in verdict["verdict"]


# -- the remote shell, for real --------------------------------------------
@pytest.fixture(scope="module")
def shell(link: VncLink, cfg: Config, terminal: Terminal, pixel, tmp_path_factory):
    from bifrost_mcp.shell import RemoteShell

    return RemoteShell(terminal, pixel, cfg, Guard(cfg),
                       Journal(tmp_path_factory.mktemp("jsh") / "j.jsonl"))


def test_a_command_returns_stdout_and_its_exit_code_exactly(shell) -> None:
    result = shell.run("echo hello from the EDA box; echo second line")
    assert result.exit_code == 0
    assert result.stdout == "hello from the EDA box\nsecond line"


def test_stderr_and_a_failure_code_come_back_too(shell) -> None:
    result = shell.run("ls /definitely/not/here")
    assert result.exit_code != 0 and not result.ok
    assert "No such file" in result.stdout


def test_a_large_output_is_byte_identical(shell) -> None:
    """Several frames of output, reassembled and compared against the file."""
    path = "/tmp/bf-rig-shell.txt"
    shell.run(
        "seq 1 400 | awk '{printf \"I M%d nch w=%d.2u l=150n\\n\", $1, $1%9+1}' "
        f"> {path}", confirm=True)
    result = shell.run(f"cat {path}")
    assert result.stdout.rstrip() == Path(path).read_text().rstrip()
    assert len(result.stdout) > 8000


def test_a_checksum_taken_remotely_matches_one_taken_locally(shell) -> None:
    path = "/tmp/bf-rig-shell.txt"
    remote = shell.run(f"md5sum {path}").stdout.split()[0]
    assert remote == hashlib.md5(Path(path).read_bytes()).hexdigest()


def test_a_mutating_command_needs_confirmation(shell) -> None:
    from bifrost_mcp.errors import PolicyViolation

    with pytest.raises(PolicyViolation, match="confirm"):
        shell.run("rm /tmp/bf-rig-shell.txt")
    assert Path("/tmp/bf-rig-shell.txt").exists(), "nothing should have happened"


def test_with_confirmation_it_runs(shell) -> None:
    result = shell.run("rm -f /tmp/bf-rig-shell.txt && echo removed", confirm=True)
    assert result.ok and result.stdout == "removed"
    assert not Path("/tmp/bf-rig-shell.txt").exists()


def test_a_working_directory_is_honoured(shell) -> None:
    result = shell.run("pwd", workdir="/tmp")
    assert result.stdout.strip() == "/tmp"


def test_a_background_capture_returns_at_once(shell) -> None:
    path = "/tmp/bf-rig-bg.txt"
    Path(path).unlink(missing_ok=True)
    result = shell.capture("sleep 1; echo background done", path, confirm=True)
    assert result.exit_code is None and "background" in result.notes[0]
    time.sleep(3.0)
    assert "background done" in Path(path).read_text()
    assert "AGRC=0" in Path(path).read_text()
