"""One session: connection, calibration, bootstrap and the high-level verbs."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np
from PIL import Image

from . import assets
from . import colorchan as cc
from . import clipboard as clipboard_mod
from . import sharedfs as sharedfs_mod
from . import dialogs as dialogs_mod
from . import ocr as ocr_mod
from . import remote as R
from . import shell as shell_mod
from . import skillcheck
from .ciw import Ciw, SkillApi
from .config import Config, Region, default_config_path
from .errors import (
    CalibrationInvalid,
    CalibrationMissing,
    PolicyViolation,
    VVError,
)
from . import transport as transport_mod
from .guard import Guard
from .sshlink import SshLink, SshUnavailable
from .journal import Journal
from .pixel import PixelChannel
from .shell import RemoteShell
from .terminal import Terminal
from .transaction import DesignTransaction, TransactionStore
from .vnc import VncLink

log = logging.getLogger(__name__)

#: Points and regions the system wants, and what each is for.
EXPECTED_POINTS = {
    "ciw_input": "the Virtuoso CIW command line, where SKILL is typed",
    "terminal": "inside an xterm on the remote desktop, used for file transfer",
    "pixel": "inside the AGENT_PX window, which carries exact reads",
}
EXPECTED_REGIONS = {
    "terminal": "the whole AGENT_PX-free xterm used for file transfer",
    "pixel": "the whole AGENT_PX window",
    "output": "the AGENT_OUT window (human-readable results, OCR fallback)",
    "ciw": "the CIW log area, for reading Virtuoso's own messages",
}


@dataclass
class ScreenshotInfo:
    """Remembers the scale of the last screenshot handed to the agent.

    Without this, an agent that reads coordinates off a downscaled image and
    passes them to set_point lands the click in the wrong window -- a mistake
    that looks exactly like "the remote machine ignored me".
    """

    scale: float = 1.0
    full_size: tuple[int, int] = (0, 0)
    image_size: tuple[int, int] = (0, 0)


class Session:
    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or Config.load()
        self.guard = Guard(self.cfg)
        self.journal = Journal()
        self.link = VncLink(self.cfg, self.guard)
        self.terminal = Terminal(self.link, self.cfg, self.guard, self.journal)
        self.pixel = PixelChannel(self.link, self.cfg, self.guard, self.journal)
        self.ciw = Ciw(self.link, self.cfg, self.guard, self.journal, self.pixel)
        self.shell = RemoteShell(self.terminal, self.pixel, self.cfg,
                                 self.guard, self.journal)
        self.skill = SkillApi(self.ciw, self.guard)
        from .mirror import Mirror
        #: Each schematic read whole, kept and checked against Virtuoso.
        self.mirror = Mirror(self.skill, self.cfg)
        # A call that may write, made inside a tool, ends the mirror's trust too.
        self.ciw.on_call = self.mirror.saw_call
        from .relay import SkillRelay
        self.relay = SkillRelay()
        self.ciw.relay = self.relay
        # The shell exists now, so a CIW timeout can ask X what is on screen
        # instead of guessing from pixels.
        self.ciw.dialog_probe = self.find_dialogs

        # Transports. The VNC channel is the floor and is always present; the
        # others are measured before they are used, never assumed.
        self.ssh = SshLink(self.cfg, self.guard)
        self.clip = clipboard_mod.ClipboardChannel(
            self.link, self.shell, self.cfg, self.guard)
        self.fs = sharedfs_mod.SharedFs(self.cfg, self.guard, self.shell)
        from .tcprelay import TcpRelayLink
        #: The TCP relay: off until tcp_relay('start', confirm=true).
        self.tcp = TcpRelayLink(self.cfg, self.guard)
        self.transports = transport_mod.Stack()
        self.transports.replace(transport_mod.Probe(
            "vnc", True,
            frozenset({transport_mod.EXEC, transport_mod.READ,
                       transport_mod.WRITE}),
            note="typed in, read back as pixels; needs nothing opened",
            rank=90, throughput=4_500,
        ))
        self.last_screenshot = ScreenshotInfo()
        self.bootstrapped = False
        #: Held by every tool (server.guarded) and by a mission's thread for
        #: each channel step, so a mission's typing and reads never interleave
        #: with a tool's. Reentrant: a tool may call another tool's code.
        self.lock = threading.RLock()
        #: Missions, by name (mission.py): sizing jobs a thread runs.
        self.missions: dict = {}
        #: Open design transactions, by name.
        self.transactions = TransactionStore()
        #: Measurement sets kept so two runs can be compared.
        self.measurements: dict[str, dict] = {}
        self.topology_choices: dict[str, dict] = {}
        self.benches: dict = {}
        #: gm/ID tables, by name. Session memory only: the designer's process.
        self.gmid: dict = {}
        #: Porting commands the designer has registered. Their
        #: flow, not ours; this only runs and checks it.
        self.hooks: dict = {}
        #: Optimisations in progress, by name.
        self.optimisations: dict = {}
        #: Fitted surrogate models by bench, Bayesian sizings and high-sigma
        #: runs by name. The training rows themselves live in the journal.
        self.surrogates: dict = {}
        self.bayes: dict = {}
        self.high_sigma: dict = {}
        #: The last probe of each farm host, and corner plans split across
        #: them, by id. Session memory, like the benches they are built from.
        self.farm_states: dict = {}
        self.farm_plans: dict = {}

    # -- status -----------------------------------------------------------
    def status(self) -> dict:
        missing_points = [n for n in EXPECTED_POINTS if n not in self.cfg.points]
        missing_regions = [n for n in EXPECTED_REGIONS if n not in self.cfg.regions]
        return {
            "connection": self.link.describe(),
            "shell_prepared": self.terminal.state.prepared,
            "remote_tools": self.terminal.state.capabilities or None,
            "pixel_channel": {
                "enabled": self.cfg.pixel_channel.enabled,
                "calibrated": self.pixel.ready,
                "bits": self.cfg.pixel_channel.bits,
                "grid": [self.cfg.pixel_channel.cols, self.cfg.pixel_channel.rows],
            },
            "ocr_available": ocr_mod.available(),
            "bootstrapped": self.bootstrapped,
            "calibration_missing": {
                "points": {n: EXPECTED_POINTS[n] for n in missing_points},
                "regions": {n: EXPECTED_REGIONS[n] for n in missing_regions},
            },
            "safety": {
                "write_libs": self.cfg.safety.write_libs,
                "dry_run": self.cfg.safety.dry_run,
                "confirm_writes": self.cfg.safety.confirm_writes,
                "stopped": self.guard.stopped,
            },
            "schematic_mirror": {
                "enabled": self.mirror.enabled,
                "off_reason": self.mirror.off_reason,
                "instances": self.mirror.instances_enabled,
                "instance_off_reason": self.mirror.instance_off_reason,
                "trust_s": self.cfg.mirror.trust_s,
                "stamp_s": self.cfg.mirror.stamp_s,
                "stamp_off_reason": self.mirror.stamp_off_reason,
                "copies": len(self.mirror.copies),
                "answers": dict(self.mirror.answers),
                "instance_answers": dict(self.mirror.instance_answers),
                "checked_by": dict(self.mirror.checked_by),
            },
            "transactions": {
                "one_trip": self.cfg.transactions.one_trip,
                # Why a commit goes a change at a time, once agent.il showed it.
                "one_trip_missing": self.skill.one_trip_missing,
                "open": [name for name, t in self.transactions.list().items()
                         if t["state"] == "open"],
            },
            "config_path": str(self.cfg.path or default_config_path()),
            "next_step": self._next_step(missing_points, missing_regions),
        }

    def _next_step(self, missing_points: list[str], missing_regions: list[str]) -> str:
        if not self.link.connected:
            return "call vnc_connect"
        if "terminal" in missing_points:
            return (
                "take a full screenshot, find an xterm on the desktop, and call "
                "set_point('terminal', x, y) inside it"
            )
        if not self.terminal.state.prepared:
            return "call terminal_prepare"
        if not self.bootstrapped:
            return "call skill_bootstrap"
        if "pixel" in missing_regions:
            return (
                "call locate_pixel_window to find the AGENT_PX window "
                "automatically, or set_region('pixel', ...) by hand"
            )
        if not self.pixel.ready:
            return "call calibrate_pixel_channel"
        if "ciw_input" in missing_points:
            return (
                "screenshot, find the CIW command line at the bottom of the "
                "Virtuoso log window, and call set_point('ciw_input', x, y)"
            )
        return "ready; try skill_run(\"ag_ping()\")"

    # -- transports -------------------------------------------------------
    def probe_transports(self) -> dict:
        """Measure what this site actually allows, and report it.

        Called explicitly rather than at connect time: probing SSH opens a
        connection and probing the clipboard runs a command on the far side,
        and neither should happen because somebody took a screenshot.
        """
        notes = []
        if self.cfg.ssh.host:
            try:
                self.transports.replace(self.ssh.probe())
            except SshUnavailable as exc:
                self.transports.replace(transport_mod.Probe(
                    "ssh", False, frozenset(), rank=10, note=str(exc)))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"the SSH probe raised {type(exc).__name__}: {exc}")
        if self.tcp.token:
            # Only a relay started this session, on request; never looked for.
            self.transports.replace(self.tcp.probe())
            if self.transports.get("tcp").available:
                self.transports.unbench("tcp")
        try:
            self.transports.replace(self.clip.probe())
        except Exception as exc:  # noqa: BLE001
            notes.append(f"the clipboard probe raised {type(exc).__name__}: {exc}")
        try:
            self.transports.replace(self.fs.probe())
        except Exception as exc:  # noqa: BLE001
            notes.append(f"the shared-filesystem probe raised "
                         f"{type(exc).__name__}: {exc}")

        report = self.transports.report()
        if notes:
            report["problems"] = notes
        return report

    def run_command(self, command: str, *, confirm: bool = False,
                    timeout_s: float = 120.0, workdir: str | None = None,
                    max_bytes: int = 60_000):
        """Run a command on the best transport that can, falling back.

        The confirm rule is applied here, before a channel is chosen, so it
        holds on every channel: SshLink.run has no confirm of its own, and
        passing it one used to fail every shell_run, SOS and migration call
        the moment SSH was the working channel.
        """
        from .tcprelay import TcpUnavailable
        runners = {"ssh": (self.ssh.run, SshUnavailable),
                   "tcp": (self.tcp.run, TcpUnavailable)}
        for probe in self._order(transport_mod.EXEC):
            if probe.name not in runners:
                break                      # the VNC channel, below
            run, failure = runners[probe.name]
            shell_mod.vet(command)
            shell_mod.require_confirm(command, confirm)
            try:
                return run(command, timeout_s=timeout_s,
                           workdir=workdir or "", max_bytes=max_bytes)
            except failure as exc:
                # A transport that fails mid-session is benched rather than
                # retried on every call, and the fallback is reported rather
                # than silent -- a result whose provenance changed without
                # anyone noticing is a result nobody can check.
                self.transports.bench(probe.name, str(exc))
        result = self.shell.run(command, confirm=confirm, timeout_s=timeout_s,
                                workdir=workdir, max_bytes=max_bytes)
        benched = [why for name, why in self.transports.benched.items() if name in runners]
        if benched:
            result.notes.append("fell back to the VNC channel: " + "; ".join(benched))
        return result

    def _order(self, capability: str) -> list:
        """The transports to try for *capability*, best first; only the pinned one if pinned."""
        choice = self.transports.choose(capability)
        if choice is None:
            return []
        if self.transports.pinned.get(capability):
            return [choice]
        return self.transports.candidates(capability)

    def read_remote(self, path: str, *,
                    max_bytes: int = 2_000_000) -> transport_mod.RemoteRead:
        """Read a file over the fastest transport that can actually serve it.

        Candidates are tried in order rather than one being picked and the
        rest skipped, because "fastest" and "able to serve this path" are
        different questions: a shared filesystem is the quickest channel there
        is and covers only what is under the share.

        The result names the transport. A number has to be traceable to how it
        was obtained, however many channels exist.
        """
        started = time.monotonic()
        readers = {
            "sharedfs": lambda: self.fs.read_file(path, max_bytes=max_bytes),
            "ssh": lambda: self.ssh.read_file(path, max_bytes=max_bytes),
            "tcp": lambda: self.tcp.read_file(path, max_bytes=max_bytes),
            "clipboard": lambda: self.clip.read_file(path, max_bytes=max_bytes),
        }
        skipped: list[str] = []

        for probe in self.transports.candidates(transport_mod.READ):
            read = readers.get(probe.name)
            if read is None:
                break                      # the pixel channel, handled below
            try:
                data = read()
            except PolicyViolation:
                raise                      # the PDK boundary is never a retry
            except FileNotFoundError as exc:
                # Not under the share. Not a fault, just not this channel's
                # job -- try the next one rather than dropping to the floor.
                skipped.append(f"{probe.name}: {exc}")
                continue
            except Exception as exc:       # noqa: BLE001
                self.transports.bench(probe.name, str(exc))
                skipped.append(f"{probe.name}: {exc}")
                continue
            return transport_mod.RemoteRead(
                data, probe.name, round(time.monotonic() - started, 3))

        read = self.pixel.read_file(path)
        return transport_mod.RemoteRead(
            read.data[:max_bytes], "vnc",
            round(time.monotonic() - started, 3),
            note="; ".join(skipped) if skipped else "",
        )

    def put_remote(self, data: bytes, remote_path: str, **kw) -> dict:
        """Write a file, verified by readback whatever carried it."""
        from .tcprelay import TcpUnavailable
        writers = {"sharedfs": (self.fs.put_file, OSError),
                   "ssh": (self.ssh.put_file, SshUnavailable),
                   "tcp": (self.tcp.put_file, TcpUnavailable)}
        for probe in self._order(transport_mod.WRITE):
            if probe.name not in writers:
                break                      # the VNC channel, below
            put, failure = writers[probe.name]
            try:
                return put(data, remote_path)
            except PolicyViolation:
                raise
            except failure as exc:
                if probe.name == "sharedfs" and isinstance(exc, FileNotFoundError):
                    continue               # not under the share: the next channel
                self.transports.bench(probe.name, str(exc))
        result = self.terminal.upload(data, remote_path, **kw)
        result.setdefault("transport", "vnc")
        return result

    # -- dialogs ----------------------------------------------------------
    def find_dialogs(self) -> dict:
        """What is open on the remote desktop, and is any of it blocking us?

        Asks X rather than reading the screen. A Virtuoso form is
        application-modal, so the xterm the shell runs in keeps working even
        while the CIW is frozen -- which is exactly the situation this has to
        answer, and exactly the situation in which SKILL cannot be used to
        ask.
        """
        try:
            screen = self.link.capture().size
        except Exception:  # noqa: BLE001
            screen = None

        probe = self.shell.run("xwininfo -root -tree", timeout_s=45.0)
        if probe.exit_code == 0 and probe.stdout.strip():
            windows = dialogs_mod.parse_xwininfo(probe.stdout)
            tool = "xwininfo"
        else:
            return {
                "available": False,
                "note": (
                    "xwininfo is not on this machine, so the window list "
                    "cannot be read. Fall back to vnc_screenshot and look. "
                    f"({probe.stdout.strip()[:200] or 'no output'})"
                ),
                "dialogs": [],
            }

        found = dialogs_mod.find_dialogs(windows, screen)
        return {
            "available": True,
            "read_with": tool,
            "summary": dialogs_mod.summarise(found),
            "dialogs": [d.as_dict() for d in found],
            "windows": len(windows),
            "note": (
                "geometry is exact, so a click lands where it is meant to "
                "rather than where a screenshot suggested. Nothing here has "
                "been dismissed."
            ),
        }

    # -- screenshots ------------------------------------------------------
    def screenshot(
        self,
        region: str | None = None,
        box: tuple[int, int, int, int] | None = None,
        max_width: int | None = 1280,
    ) -> tuple[bytes, dict]:
        target: Region | None = None
        if box is not None:
            target = Region(*box)
        elif region:
            target = self.cfg.region(region)
        image = self.link.capture(target)
        full = image.size
        data = VncLink.png_bytes(image, max_width)
        shown = Image.open(__import__("io").BytesIO(data)).size
        scale = shown[0] / full[0] if full[0] else 1.0
        if target is None:
            self.last_screenshot = ScreenshotInfo(scale, full, shown)
        meta = {
            "full_size": list(full),
            "image_size": list(shown),
            "scale": round(scale, 4),
            "origin": [target.x, target.y] if target else [0, 0],
        }
        if scale < 0.999:
            meta["coordinate_note"] = (
                f"this image is scaled to {scale:.3f} of the real screen. Either "
                "divide coordinates you read off it by that factor, or pass "
                "space='image' to set_point/set_region and the server will do it."
            )
        return data, meta

    def to_screen(self, x: float, y: float, space: str) -> tuple[int, int]:
        if space == "screen":
            return int(round(x)), int(round(y))
        if space != "image":
            raise VVError(f"space must be 'screen' or 'image', not {space!r}")
        info = self.last_screenshot
        if not info.scale:
            raise CalibrationMissing(
                "no full screenshot has been taken yet, so image coordinates "
                "cannot be converted; call vnc_screenshot first"
            )
        return int(round(x / info.scale)), int(round(y / info.scale))

    # -- finding the pixel window ----------------------------------------
    def px_geometry_hint(self) -> tuple[int, int]:
        """Cell dimensions from the configured AGENT_PX geometry string."""
        text = (self.cfg.remote.px_geometry or "").split("+")[0]
        try:
            cols, rows = text.lower().split("x")
            return int(cols), int(rows)
        except ValueError:
            return 200, 52

    def locate_pixel_window(
        self,
        *,
        cols: int | None = None,
        rows: int | None = None,
        repaint: bool | None = None,
    ) -> dict:
        """Find the AGENT_PX window by its unmistakable calibration frame.

        A dense red/green checkerboard across a whole window is not something
        else on a Virtuoso desktop looks like, so one full screenshot is enough
        -- which saves the agent from reading window edges off a scaled-down
        picture by eye.

        The ordering here matters.  On a first run the window's position is
        exactly what is not known yet, so there is nowhere to type a repaint
        command *to*.  skill_bootstrap therefore launches AGENT_PX already
        painting its calibration frame, and this just looks.  Once the point is
        calibrated, a repaint is both possible and better, because it uses the
        terminal's real cell count rather than the geometry it was asked for.
        """
        if repaint is None:
            repaint = "pixel" in self.cfg.points
        if repaint:
            terminal = self.terminal_for_pixel()
            terminal.prepare()
            cols, rows = terminal.terminal_size()
            terminal.send(
                f"sh {R.sh_path(self.pixel.script)} cal {cols} {rows - 1}"
            )
            time.sleep(1.2)
        elif cols is None or rows is None:
            cols, rows = self.px_geometry_hint()
        data_rows = rows - 1
        screen = self.link.capture_stable(None, attempts=6, interval=0.3)
        box = _find_checkerboard(screen)
        if box is None:
            raise CalibrationInvalid(
                "could not find the calibration checkerboard anywhere on screen. "
                "Is the AGENT_PX window open, unobscured and entirely on screen? "
                "Is point 'pixel' inside it?"
            )
        # The checkerboard is only the top eight rows of the calibration frame;
        # below it sit the palette rows, which are not red or green and so are
        # not part of the detected band. Derive the cell pitch from the band and
        # extend it down over the whole grid, or the region would cover a
        # fraction of the window and every later read would fall outside it.
        x, y, w, band_h = box
        cell_h = band_h / 8.0
        h = int(round(data_rows * cell_h))
        screen_w, screen_h = screen.size
        w = min(w, screen_w - x)
        h = min(h, screen_h - y)
        if h < band_h:
            raise CalibrationInvalid(
                f"the {cols}x{data_rows} grid needs {data_rows * cell_h:.0f} pixels "
                f"of height but only {h} are on screen below y={y}. Move the "
                "AGENT_PX window up, or make its font smaller."
            )
        self.cfg.set_region("pixel", x, y, w, h)
        if "pixel" not in self.cfg.points:
            self.cfg.set_point("pixel", x + w // 2, y + h // 2)
        self.cfg.save()
        return {
            "region": {"x": x, "y": y, "w": w, "h": h},
            "terminal_cells": [cols, rows],
            "repainted": repaint,
            "note": "now call calibrate_pixel_channel",
        }

    def terminal_for_pixel(self) -> Terminal:
        return self.pixel.terminal

    # -- bootstrap --------------------------------------------------------
    def bootstrap(
        self,
        *,
        strip_comments: bool = True,
        start_windows: bool = True,
        reupload: bool = False,
        progress: Callable[[str], None] | None = None,
    ) -> dict:
        """Put ag_px.sh and agent.il on the box and load the SKILL.

        A file already on the box from an earlier session, with the same size
        and checksum, is not typed again unless reupload is set.
        """
        def say(message: str) -> None:
            log.info("%s", message)
            if progress:
                progress(message)

        steps: list[dict] = []
        say("preparing the remote shell")
        state = self.terminal.prepare()
        steps.append({"step": "terminal_prepare", "capabilities": state.capabilities})

        home = self.cfg.remote.home
        say("checking the SKILL source before spending minutes typing it")
        agent_src = assets.read_asset("agent.il")
        report = skillcheck.check(agent_src)
        if not report.ok:
            raise VVError("agent.il failed its own checks:\n" + report.render())
        payload = assets.strip_skill_comments(agent_src) if strip_comments else agent_src
        if strip_comments and not skillcheck.check(payload).ok:
            raise VVError("stripping comments broke agent.il; upload it verbatim instead")

        say("uploading ag_px.sh")
        px_result = self.terminal.upload(
            assets.read_asset("ag_px.sh").encode("ascii"), f"{home}/ag_px.sh",
            skip_if_same=not reupload,
        )
        steps.append({"step": "upload ag_px.sh", **_brief(px_result)})

        say(f"uploading agent.il ({len(payload)} bytes)")
        il_result = self.terminal.upload(payload.encode("ascii"), f"{home}/agent.il",
                                         skip_if_same=not reupload)
        steps.append({"step": "upload agent.il", **_brief(il_result)})
        # Keep the typing speed this link was found to take, for next time.
        self.cfg.save()

        if start_windows:
            say("starting the AGENT_PX and AGENT_OUT windows")
            remote = self.cfg.remote
            cols, rows = self.px_geometry_hint()
            # Start it already painting the calibration frame, so
            # locate_pixel_window has something to find before anyone knows
            # where the window is to type into it.
            self.terminal.send(
                f"xterm -T AGENT_PX -fa 'Monospace' -fs {remote.px_font_size} "
                f"-geometry {remote.px_geometry} -bg black -fg white -b 0 "
                f"-e sh -c 'sh {R.sh_path(home + '/ag_px.sh')} cal {cols} "
                f"{rows - 1}; exec sh' &"
            )
            time.sleep(1.5)
            self.terminal.send(
                f"( if command -v watch >/dev/null 2>&1; then "
                f"xterm -T {remote.viewer_title} -fa '{remote.viewer_font}' "
                f"-fs {remote.viewer_font_size} -geometry {remote.viewer_geometry} "
                f"-bg black -fg white -e watch -t -n1 cat {R.sh_path(remote.out_file)}; "
                f"else xterm -T {remote.viewer_title} -fa '{remote.viewer_font}' "
                f"-fs {remote.viewer_font_size} -geometry {remote.viewer_geometry} "
                f"-bg black -fg white -e sh -c 'while true; do clear; "
                f"cat {R.sh_path(remote.out_file)}; sleep 1; done'; fi ) &"
            )
            time.sleep(1.5)
            steps.append({"step": "windows started", "note":
                          "call locate_pixel_window next"})

        self.bootstrapped = True
        return {
            "home": home,
            "agent_il_bytes": len(payload),
            "stripped": strip_comments,
            "steps": steps,
            "next": (
                "load the SKILL into Virtuoso: set_point('ciw_input', ...) then "
                "load_skill(). Until then nothing has touched Virtuoso itself."
            ),
        }

    def transaction(self, name: str, lib: str, cell: str,
                    view: str = "schematic") -> DesignTransaction:
        tx = DesignTransaction(
            api=self.skill, guard=self.guard, journal=self.journal,
            lib=lib, cell=cell, view=view,
            # The snapshot comes through the schematic mirror, checked first.
            read=self.mirror.read,
            one_trip=self.cfg.transactions.one_trip,
        )
        self.transactions.open(name, tx)
        return tx

    def read_circuit(self, lib: str, cell: str, view: str = "schematic", *,
                     fresh: bool = False):
        """Read a schematic exactly and turn it into a circuit graph.

        The read goes through the schematic mirror: from its copy while that
        is trusted, else checked against Virtuoso first (fresh=True always
        checks).
        """
        from .topology import Circuit

        full = self.mirror.read(lib, cell, view, fresh=fresh)
        if not full.ok:
            raise VVError(f"could not read {lib}/{cell}: {full.status}\n{full.text}")
        circuit = Circuit.from_netlist(full.lines)
        return circuit, full

    def verify_ciw(self, *, timeout_s: float = 30.0) -> dict:
        """Prove that the window at point 'ciw_input' really is the CIW.

        Over VNC the only evidence about a window is what it looks like, and
        the cost of being wrong is high: a stream of SKILL typed into a text
        editor lands in someone's file, and typed into a shell runs as
        commands. So before anything is loaded, a one-line probe is sent that
        writes a token to /tmp, and the *terminal* -- a window we have already
        confirmed -- is asked whether the file appeared.

        The probe is harmless wherever it lands: it is a single errset-wrapped
        SKILL expression, which a shell rejects as a syntax error and an editor
        merely inserts.
        """
        token = secrets.token_hex(3)
        path = f"/tmp/ag_ciw_{token}.txt"
        probe = (
            f'errset(let( (p) p = outfile("{path}" "w") '
            f'fprintf(p "AGCIW {token}") close(p) t) nil)'
        )
        self.terminal.prepare()
        point = self.cfg.point("ciw_input").as_tuple()
        self.link.type_line(probe, focus_point=point)
        self.journal.record("verify_ciw", token=token, probe=probe)

        deadline = time.monotonic() + timeout_s
        found = False
        while time.monotonic() < deadline:
            if self.terminal.exists(path):
                found = True
                break
            time.sleep(1.0)
        if found:
            self.terminal.send(f"rm -f {R.sh_path(path)}")
        return {
            "is_ciw": found,
            "point": list(point),
            "probe": probe,
            "verdict": (
                "confirmed: that window evaluated SKILL, so it is the CIW"
                if found else
                "NOT confirmed: nothing evaluated the probe within "
                f"{timeout_s:.0f}s. Either point 'ciw_input' is on the wrong "
                "window, Virtuoso is busy, or a modal dialog is blocking it. "
                "Do not load the SKILL until this passes -- check a full "
                "screenshot first."
            ),
        }

    def load_skill(self, *, force: bool = False) -> dict:
        """Type the load() into the CIW.  The first thing that touches Virtuoso."""
        path = f"{self.cfg.remote.home}/agent.il"
        point = self.cfg.point("ciw_input").as_tuple()
        if not force:
            check = self.verify_ciw()
            if not check["is_ciw"]:
                raise VVError(
                    "refusing to type a load() into a window that has not been "
                    "confirmed as the CIW.\n" + check["verdict"] +
                    "\nPass force=true only if you are certain."
                )
        self.link.type_line(
            f'load(simplifyFilename("{path}"))', focus_point=point
        )
        self.journal.record("load_skill", path=path)
        # It may be another Virtuoso now: learn its release again, and give
        # the schematic mirror another try with this agent.il.
        self.ciw.forget_release()
        self.mirror.reset()
        self.skill.one_trip_missing = None
        time.sleep(2.0)
        return {
            "loaded": path,
            "note": (
                "agent.il writes a banner to the output file as it loads; read it "
                "with read_output to confirm, then try skill_run('ag_ping()')"
            ),
        }


def _brief(result: dict) -> dict:
    return {
        key: result[key]
        for key in ("bytes", "wire_bytes", "compressed", "lines_typed",
                    "chunk_retries", "seconds", "key_delay_ms", "skipped",
                    "checksum")
        if key in result
    }


def _find_checkerboard(image: Image.Image) -> tuple[int, int, int, int] | None:
    """Bounding box of a dense red/green checkerboard, if one is on screen."""
    arr = np.asarray(image.convert("RGB"), dtype=np.int16)
    red = np.array(cc.DEFAULT_XTERM_PALETTE[1], dtype=np.int16)
    green = np.array(cc.DEFAULT_XTERM_PALETTE[2], dtype=np.int16)
    tol = 40
    mask = (
        (np.abs(arr - red).sum(axis=2) < tol) | (np.abs(arr - green).sum(axis=2) < tol)
    )
    if mask.sum() < 5000:
        return None

    def band(profile: np.ndarray, threshold: float) -> tuple[int, int] | None:
        hot = profile > threshold
        best = cur = None
        for i, flag in enumerate(hot):
            if flag:
                cur = i if cur is None else cur
            elif cur is not None:
                if best is None or i - cur > best[1] - best[0]:
                    best = (cur, i)
                cur = None
        if cur is not None and (best is None or len(hot) - cur > best[1] - best[0]):
            best = (cur, len(hot))
        return best

    rows = band(mask.mean(axis=1), 0.25)
    if rows is None:
        return None
    sub = mask[rows[0]:rows[1]]
    cols = band(sub.mean(axis=0), 0.25)
    if cols is None:
        return None
    x, w = cols[0], cols[1] - cols[0]
    y, h = rows[0], rows[1] - rows[0]
    if w < 80 or h < 80:
        return None
    return int(x), int(y), int(w), int(h)
