"""Persistent, human-editable configuration.

Everything the server learns about a particular desktop -- where the CIW input
line is, how big a terminal character cell is, which libraries may be written --
lives in one JSON file so a calibration survives restarts.

The VNC password is deliberately *not* part of this file.  It is read from the
``VNC_PASSWORD`` environment variable at connect time and never written to disk.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .errors import CalibrationMissing

CONFIG_ENV = "VIRTUOSO_VNC_CONFIG"
DEFAULT_CONFIG_DIR = Path(os.path.expanduser("~")) / ".config" / "bifrost-mcp"


def default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return DEFAULT_CONFIG_DIR / "config.json"


@dataclass
class Point:
    x: int
    y: int

    def as_tuple(self) -> tuple[int, int]:
        return self.x, self.y


@dataclass
class Region:
    x: int
    y: int
    w: int
    h: int

    def as_box(self) -> tuple[int, int, int, int]:
        """PIL-style (left, upper, right, lower)."""
        return self.x, self.y, self.x + self.w, self.y + self.h

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


@dataclass
class ConnectionCfg:
    host: str = "localhost"
    port: int = 5901
    #: Seconds to wait for any single RFB round trip.
    timeout_s: float = 20.0
    #: Attempts and backoff used by reconnect().
    retries: int = 4
    backoff_s: float = 1.5
    backoff_max_s: float = 20.0
    #: Request the cursor as a pseudo-encoding so the pointer is never composited
    #: into the framebuffer.  Without this a mouse pointer parked over the output
    #: window corrupts whatever is underneath it.
    hide_cursor: bool = True
    #: Where to leave the pointer when it is not being used, in screen coords.
    #: ``None`` means "bottom-right corner of the framebuffer".
    park: Point | None = None
    #: Put the pointer back on the last clicked point before typing.  Required
    #: on focus-follows-mouse desktops, which is most stock EDA setups;
    #: harmless everywhere else.
    restore_focus_before_typing: bool = True


@dataclass
class TypingCfg:
    #: Delay between individual key presses.  0.012 is comfortable on a LAN;
    #: raise it to 0.05+ on a congested VPN if verification starts failing.
    key_delay_s: float = 0.012
    #: Extra pause after Return, to let the remote side start processing.
    newline_delay_s: float = 0.05
    #: Pause inserted every ``chunk_chars`` characters so a slow remote input
    #: queue can drain instead of overflowing.
    chunk_chars: int = 180
    chunk_pause_s: float = 0.12
    #: Click the target point before typing into it.
    click_before_type: bool = True
    #: Pause after the focus click before the first keystroke.
    focus_settle_s: float = 0.15
    #: How many times to retype a string whose verification failed.
    retries: int = 2
    #: Multiplier applied to key_delay_s on each retry.
    retry_slowdown: float = 2.5
    #: Type calls that go together (skill_batch's; a long transaction plan's
    #: parts, where they fit) as one call when agent.il 1.6.0 is loaded
    #: (ag_rqMany): one typed line and one read for up to 20 expressions,
    #: instead of a line and a read each.
    batch: bool = True


@dataclass
class UploadCfg:
    #: base64 characters per typed line.  76 keeps every line inside an 80-column
    #: terminal, which matters because a wrapped line is still correct but much
    #: harder to eyeball when something goes wrong.
    line_chars: int = 76
    #: Lines per heredoc.  Each chunk is checksummed independently and can be
    #: retried on its own, so a dropped keystroke costs one chunk, not the file.
    chunk_lines: int = 40
    #: Retries per chunk before giving up.
    chunk_retries: int = 3
    #: Seconds to wait for a chunk's checksum reply.
    verify_timeout_s: float = 20.0
    #: Learn how fast this link takes an upload: type faster after each chunk
    #: that verifies first time, slow down on a mismatch, and never again go
    #: as fast as a speed that failed. Every chunk is checksummed either way,
    #: so speed costs at most a retyped chunk, never a wrong byte.
    adaptive: bool = True
    #: The fastest it will try, and the slowest it will back off to.
    min_key_delay_s: float = 0.004
    max_key_delay_s: float = 0.15
    #: Each clean chunk multiplies the delay by this.
    speedup_factor: float = 0.7
    #: The delay that last worked, remembered so the next session starts
    #: there instead of at typing.key_delay_s. Cleared by a reconnect.
    learned_key_delay_s: float | None = None


@dataclass
class PixelChannelCfg:
    """The exact (non-OCR) read-back channel.

    Text is rendered as a grid of coloured terminal cells and decoded from the
    framebuffer.  Because vncdotool requests the RAW encoding, pixels arrive
    losslessly, so a CRC-checked frame is byte-exact -- no OCR guesswork.
    """

    enabled: bool = True
    #: Bits carried per cell: 8 -> 256 colours (only when calibration proves
    #: them distinct), 4 -> 16, 2 -> 4, 1 -> 2. Three is refused: it does not
    #: divide a byte.
    #: The reader automatically steps down on repeated CRC failures.
    bits: int = 4
    #: Learned geometry (filled in by calibrate_pixel_channel).
    cell_w: float | None = None
    cell_h: float | None = None
    origin_x: float | None = None
    origin_y: float | None = None
    cols: int | None = None
    rows: int | None = None
    #: Learned palette: index -> [r, g, b] as measured on this desktop.
    palette: list[list[int]] = field(default_factory=list)
    #: Try 8-bit cells at calibration: all 256 xterm colours must be proven
    #: distinct on this desktop, and then a full frame is timed at 4 and at 8
    #: bits; 8 is used only if it moves data at least 1.25 times as fast. An
    #: 8-bit frame holds twice the bytes but paints slower, so it wins where
    #: each screen capture is slow, not where painting is most of the time.
    try_8bit: bool = True
    #: The 256 colours as measured, when 8-bit cells were proven.
    palette8: list[list[int]] = field(default_factory=list)
    #: Frames to capture before giving up on a CRC match.
    read_retries: int = 4
    #: Seconds between capture attempts while waiting for a frame.
    poll_s: float = 0.35
    #: Seconds between decode attempts once a render has been asked for. A
    #: failed decode means the frame was captured mid-repaint, and the next
    #: capture is cheap, so this is short on purpose.
    retry_s: float = 0.05
    #: Total seconds to wait for a frame carrying the expected nonce.
    frame_timeout_s: float = 45.0
    #: Read a multi-frame file with one typed command: the remote side paints
    #: each frame and waits for a single keystroke before the next. Typing a
    #: command per frame was most of the cost of a read. Off: one command per
    #: frame, as before.
    stream: bool = True
    #: Ask the remote side to gzip a file before painting it, when that is
    #: smaller: netlists, logs and PSF text shrink several times, so far fewer
    #: frames cross. gzip's own CRC then checks the whole file once joined.
    compress: bool = True


@dataclass
class SafetyCfg:
    #: Libraries the SKILL layer is allowed to modify.  Anything else is
    #: read-only, enforced both here and inside agent.il.
    write_libs: list[str] = field(default_factory=lambda: ["agent_scratch"])
    #: When true, mutating tools report what they would do and change nothing.
    dry_run: bool = False
    #: Ceiling on desktop actions per minute (typing runs, key presses,
    #: clicks): a guard against a runaway loop on the shared VNC desktop.
    #: SSH and the shared filesystem are not counted. 0 turns it off.
    actions_per_minute: int = 240
    #: Refuse to type anything matching these (case-insensitive) substrings.
    #: Defence in depth against an agent improvising a destructive SKILL form.
    forbidden_substrings: list[str] = field(
        default_factory=lambda: [
            "ddDeleteObj", "dbDeleteObject", "deleteCellView", "ddDeleteLib",
            "hiQuit", "exit(", "rm -rf", "dbPurge", "ddDelete",
        ]
    )
    #: Require explicit confirm=True on tools that write design data.
    confirm_writes: bool = True
    #: Refuse, before typing it, a call that this Virtuoso release's
    #: compatibility record (skill_selftest) says will not work, and say what
    #: to do instead. false lets every call through to be tried.
    skill_gate: bool = True


@dataclass
class RemoteCfg:
    #: Directory created on the EDA box to hold agent.il, logs and the journal.
    home: str = "~/.bifrost"
    #: Where paginated output is written.  $USER is expanded remotely.
    out_file: str = "/tmp/ag_out_$USER.txt"
    #: Title given to the read-back xterm so a human can find it.
    viewer_title: str = "AGENT_OUT"
    #: Page geometry used by ag_emit.
    page_lines: int = 40
    page_cols: int = 108
    #: Font used for the viewer window.  Large enough that OCR has a chance.
    viewer_font: str = "Monospace"
    viewer_font_size: int = 14
    viewer_geometry: str = "116x44+40+40"
    #: Geometry for the pixel-channel window.  Small font = more capacity.
    px_font_size: int = 7
    px_geometry: str = "200x52+0+0"


@dataclass
class OcrCfg:
    enabled: bool = True
    #: tesseract page segmentation mode.  6 = "assume a uniform block of text",
    #: which is right for a terminal window.
    psm: int = 6
    #: Upscale factor applied before OCR; tesseract is happier with big glyphs.
    upscale: float = 2.0
    #: Restrict recognition to characters that can appear in SKILL output.
    whitelist: str = ""


@dataclass
class SshCfg:
    """The fast transport, for sites that allow it.

    Off until a host is set. Nothing here holds a password: key files and the
    SSH agent are the way in, so no secret is written to a config file that
    ends up in a repository or an audit record.
    """

    host: str = ""
    user: str = ""
    port: int = 22
    #: Private key. Empty means the SSH agent or the default identities.
    key_file: str = ""
    #: Overrides the system known_hosts when set.
    known_hosts: str = ""
    #: Accept a host never seen before. A host whose key has *changed* is
    #: refused either way, which is the case that matters. Off by default: an
    #: agent that accepts any key it is offered can be handed another machine.
    trust_on_first_use: bool = False
    #: Prefer SSH for file reads and writes once it is working.
    use_for_files: bool = True


@dataclass
class FarmCfg:
    """Other machines that may run corner simulations, and the licence rule.

    Empty until a host is added. Every host must see the design server's
    simulation directory, which farm_hosts checks rather than assumes. Nothing
    here holds a password.
    """

    #: One dict per machine: name, route ("primary" for the design server
    #: itself, "via_primary" to ssh from it, "ssh" to connect from here),
    #: host, user, port, key_file, known_hosts, trust_on_first_use, slots
    #: (runs at once), workdir (where cds.lib is), ocean, setup (sh file).
    hosts: list[dict] = field(default_factory=list)
    #: Licences always left for the rest of the team, whatever a plan wants.
    leave_free: int = 1
    #: The simulator licence feature, as lmstat names it.
    licence_feature: str = ""
    #: The lmstat command, if "lmstat -a" is not right at this site.
    licence_command: str = ""
    #: Never more runs at once than this, however many licences are free.
    max_parallel: int = 8


@dataclass
class SharedFsCfg:
    """A directory the EDA box and this machine both mount.

    The fastest channel available and the only one that needs nobody's
    permission: the access already exists, it is just not being used. The
    mapping between the two names for the same directory is measured, never
    guessed, so this stays enabled safely.
    """

    enabled: bool = True
    #: Extra places to look for the share, searched before the usual ones.
    #: The designer knows where their site mounts /proj; we do not.
    search_paths: list[str] = field(default_factory=list)


@dataclass
class ClipboardCfg:
    """Server-to-client cut text: a fast read path, where it is left on.

    Many sites disable paste into the session while leaving copy out of it
    alone, because copy-out of a locked desktop looks harmless. Where that is
    true it is a byte-exact text channel at no cost, so it is worth probing
    rather than assuming.
    """

    enabled: bool = True
    #: How long to wait for the server to send cut text after asking for it.
    timeout_s: float = 6.0
    #: Largest payload to accept in one read.
    max_bytes: int = 200_000


@dataclass
class SosCfg:
    """Cadence SOS, where many analog teams keep their cellviews.

    The command name differs between sites, so it is configurable and never
    assumed. Nothing here is required: a site without SOS simply reports it
    as unavailable.
    """

    #: How SOS is invoked here. Some sites wrap it in a site script.
    command: str = "sos"
    #: Refuse a check-in whose comment says nothing. The history is the only
    #: record of why a device changed.
    require_real_comments: bool = True


@dataclass
class PdkCfg:
    """Where the PDK lives, so the tool can refuse to read inside it.

    One rule, and only one: the contents of a file under one of these roots
    are never returned. The paths themselves are passed to simulators freely,
    and anything those simulators produce is an ordinary result with no
    restriction attached.
    """

    #: Off until a root is declared -- an empty allowlist that blocks nothing
    #: is honest, and a tool that claims a boundary it has not been given is
    #: worse than one that says it has none.
    enabled: bool = True
    #: Absolute paths on the EDA machine. Declared by the designer, who is the
    #: only one who knows where their foundry kit is installed.
    roots: list[str] = field(default_factory=list)


@dataclass
class MirrorCfg:
    """The schematic mirror: each schematic and instance read, kept on the
    laptop (mirror.py).

    A read is answered from the kept copy, with no call to Virtuoso, while
    the copy was checked less than trust_s seconds ago and no tool that
    could change a design has run since; otherwise one short call checks it
    first. A change the designer makes in Virtuoso therefore shows at most
    trust_s seconds late; fresh=true on a read always checks.

    Virtuoso answers a check by the change stamp (agent.il 1.4.0), without
    reading the cell, only where the stamp shows nothing can have changed,
    and reads the cell at least every stamp_s seconds per copy. The stamp
    rests on SKILL that has not been confirmed on every release, so by
    default it is used only where skill_selftest's stamp check has passed.
    """

    enabled: bool = True
    #: Seconds a check against Virtuoso is trusted for. 0 checks every read.
    trust_s: float = 10.0
    #: Seconds a copy may be confirmed by the change stamp alone since
    #: Virtuoso last read the cell and compared it. 0 reads the cell at
    #: every check (the stamp off).
    stamp_s: float = 60.0
    #: Use the change stamp only on a Virtuoso release whose skill_selftest
    #: (behaviour=true) stamp check passed with the loaded agent.il. False
    #: uses it wherever agent.il can work it out, until a failed check
    #: refuses it; only for a release checked by hand (manual-test-checklist
    #: 7u).
    stamp_needs_selftest: bool = True


@dataclass
class TransactionsCfg:
    """Edits that land together or not at all (tx_begin, tx_stage, tx_commit).

    With agent.il 1.5.0 a commit goes to Virtuoso as one call (ag_txCommit):
    every change is checked, set, read back and saved there, or none is
    written, so fifty edits take one round trip instead of a hundred or so.
    Where this agent.il has no ag_txCommit, the compatibility record refuses
    it, or a value cannot travel in a plan, the commit sets and re-reads one
    change at a time instead, as before.
    """

    #: Commit in one call where agent.il can. False always takes the path of
    #: a call per change.
    one_trip: bool = True


@dataclass
class Config:
    connection: ConnectionCfg = field(default_factory=ConnectionCfg)
    typing: TypingCfg = field(default_factory=TypingCfg)
    upload: UploadCfg = field(default_factory=UploadCfg)
    pixel_channel: PixelChannelCfg = field(default_factory=PixelChannelCfg)
    safety: SafetyCfg = field(default_factory=SafetyCfg)
    remote: RemoteCfg = field(default_factory=RemoteCfg)
    ocr: OcrCfg = field(default_factory=OcrCfg)
    pdk: PdkCfg = field(default_factory=PdkCfg)
    sos: SosCfg = field(default_factory=SosCfg)
    ssh: SshCfg = field(default_factory=SshCfg)
    sharedfs: SharedFsCfg = field(default_factory=SharedFsCfg)
    clipboard: ClipboardCfg = field(default_factory=ClipboardCfg)
    farm: FarmCfg = field(default_factory=FarmCfg)
    mirror: MirrorCfg = field(default_factory=MirrorCfg)
    transactions: TransactionsCfg = field(default_factory=TransactionsCfg)
    points: dict[str, Point] = field(default_factory=dict)
    regions: dict[str, Region] = field(default_factory=dict)
    #: Saved per-machine setups. Calibration is specific to one desktop
    #: layout, so somebody with two design servers needs two of everything;
    #: a profile is that whole set under a name.
    profiles: dict[str, dict] = field(default_factory=dict)
    active_profile: str = ""
    #: What skill_selftest found, per Virtuoso release (the getVersion()
    #: string): which functions agent.il needs are defined there, what the
    #: release's documentation says about them, and which behaviour checks
    #: passed. The gate in ciw.py reads it.
    compat: dict[str, dict] = field(default_factory=dict)
    path: Path | None = None

    # -- named geometry ---------------------------------------------------
    def point(self, name: str) -> Point:
        try:
            return self.points[name]
        except KeyError:
            raise CalibrationMissing(
                f"no point named {name!r}; known points: {sorted(self.points) or 'none'}"
            ) from None

    def region(self, name: str) -> Region:
        try:
            return self.regions[name]
        except KeyError:
            raise CalibrationMissing(
                f"no region named {name!r}; known regions: {sorted(self.regions) or 'none'}"
            ) from None

    def set_point(self, name: str, x: int, y: int) -> None:
        self.points[name] = Point(int(x), int(y))

    def set_region(self, name: str, x: int, y: int, w: int, h: int) -> None:
        if w <= 0 or h <= 0:
            raise ValueError("region width and height must be positive")
        self.regions[name] = Region(int(x), int(y), int(w), int(h))

    # -- profiles ---------------------------------------------------------
    def snapshot(self) -> dict:
        """Everything that is specific to one machine and one window layout."""
        return {
            "connection": {
                "host": self.connection.host, "port": self.connection.port,
            },
            "points": {k: asdict(v) for k, v in self.points.items()},
            "regions": {k: asdict(v) for k, v in self.regions.items()},
            "pixel_channel": asdict(self.pixel_channel),
            "remote": asdict(self.remote),
            "safety": {"write_libs": list(self.safety.write_libs)},
        }

    def save_profile(self, name: str) -> dict:
        self.profiles[name] = self.snapshot()
        self.active_profile = name
        return {"profile": name, "points": sorted(self.points),
                "regions": sorted(self.regions),
                "host": f"{self.connection.host}::{self.connection.port}"}

    def use_profile(self, name: str) -> dict:
        if name not in self.profiles:
            raise CalibrationMissing(
                f"no profile named {name!r}; saved profiles: "
                f"{sorted(self.profiles) or 'none'}"
            )
        data = self.profiles[name]
        self.connection.host = data["connection"]["host"]
        self.connection.port = int(data["connection"]["port"])
        self.points = {k: Point(**v) for k, v in data.get("points", {}).items()}
        self.regions = {k: Region(**v) for k, v in data.get("regions", {}).items()}
        for key, value in (data.get("pixel_channel") or {}).items():
            if hasattr(self.pixel_channel, key):
                setattr(self.pixel_channel, key, value)
        for key, value in (data.get("remote") or {}).items():
            if hasattr(self.remote, key):
                setattr(self.remote, key, value)
        libs = (data.get("safety") or {}).get("write_libs")
        if libs:
            self.safety.write_libs = list(libs)
        self.active_profile = name
        return {"profile": name,
                "host": f"{self.connection.host}::{self.connection.port}",
                "points": sorted(self.points), "regions": sorted(self.regions),
                "note": "calibration restored; reconnect with vnc_connect"}

    def delete_profile(self, name: str) -> dict:
        if name not in self.profiles:
            raise CalibrationMissing(f"no profile named {name!r}")
        del self.profiles[name]
        if self.active_profile == name:
            self.active_profile = ""
        return {"deleted": name, "remaining": sorted(self.profiles)}

    def list_profiles(self) -> dict:
        return {
            "active": self.active_profile or None,
            "profiles": {
                name: {
                    "host": f"{d['connection']['host']}::{d['connection']['port']}",
                    "points": sorted(d.get("points", {})),
                    "regions": sorted(d.get("regions", {})),
                    "calibrated": bool((d.get("pixel_channel") or {}).get("palette")),
                }
                for name, d in self.profiles.items()
            },
        }

    # -- persistence ------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("path", None)
        d["points"] = {k: asdict(v) for k, v in self.points.items()}
        d["regions"] = {k: asdict(v) for k, v in self.regions.items()}
        if self.connection.park is not None:
            d["connection"]["park"] = asdict(self.connection.park)
        return d

    def save(self, path: Path | None = None) -> Path:
        target = Path(path or self.path or default_config_path())
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        # Write atomically: a half-written config after a crash would strand the
        # next session with no calibration at all.
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".config-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.path = target
        return target

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        target = Path(path or default_config_path())
        cfg = cls()
        cfg.path = target
        if not target.exists():
            return cfg
        with target.open(encoding="utf-8") as fh:
            raw = json.load(fh)
        return cls.from_dict(raw, path=target)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], path: Path | None = None) -> "Config":
        cfg = cls()
        cfg.path = path

        def fill(section: Any, data: Any) -> None:
            if not isinstance(data, dict):
                return
            for key, value in data.items():
                if hasattr(section, key):
                    setattr(section, key, value)

        fill(cfg.connection, raw.get("connection"))
        park = raw.get("connection", {}).get("park")
        cfg.connection.park = Point(**park) if isinstance(park, dict) else None
        fill(cfg.typing, raw.get("typing"))
        fill(cfg.upload, raw.get("upload"))
        fill(cfg.pixel_channel, raw.get("pixel_channel"))
        fill(cfg.safety, raw.get("safety"))
        fill(cfg.remote, raw.get("remote"))
        fill(cfg.ocr, raw.get("ocr"))
        # Every section save() writes is read back. A PDK root that silently
        # vanished on restart would leave the boundary down with nobody told.
        fill(cfg.pdk, raw.get("pdk"))
        fill(cfg.sos, raw.get("sos"))
        fill(cfg.ssh, raw.get("ssh"))
        fill(cfg.sharedfs, raw.get("sharedfs"))
        fill(cfg.clipboard, raw.get("clipboard"))
        fill(cfg.farm, raw.get("farm"))
        fill(cfg.mirror, raw.get("mirror"))
        fill(cfg.transactions, raw.get("transactions"))
        for name, p in (raw.get("points") or {}).items():
            cfg.points[name] = Point(int(p["x"]), int(p["y"]))
        for name, r in (raw.get("regions") or {}).items():
            cfg.regions[name] = Region(int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"]))
        cfg.profiles = dict(raw.get("profiles") or {})
        cfg.active_profile = raw.get("active_profile") or ""
        cfg.compat = {k: v for k, v in (raw.get("compat") or {}).items() if isinstance(v, dict)}
        return cfg


def env_password() -> str | None:
    """Read the VNC password from the environment, never from config."""
    for var in ("VNC_PASSWORD", "VIRTUOSO_VNC_PASSWORD"):
        value = os.environ.get(var)
        if value:
            return value
    return None
