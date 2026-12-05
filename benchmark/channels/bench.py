"""Channel throughput and error rate, measured on the live Xvnc rig.

What it measures, with the server's own code (no shortcut around it):

* **Pixel channel reads** (`PixelChannel.read_file`): a file on the "remote"
  side painted as coloured cells and decoded from the framebuffer. For each
  bit depth and payload: bytes per second, frames per second, CRC retries
  (an error caught and re-read) and errors (a read that raised, or returned
  bytes that differ from the file). Each bit depth gets the short render
  command a channel calibrated at that depth would use.
* **Terminal uploads** (`Terminal.upload`): bytes typed into the terminal,
  decoded on the far side and checksum-verified.
* **Remote shell round trips** (`RemoteShell.run`): one short command,
  start to exit code.

``--repo`` measures another checkout's channel code (its server package and
its ``skill/ag_px.sh``), so the same harness gives a before and an after.
Options that checkout does not have (8-bit cells, compression, streaming)
are left out, not faked.

What it is not: the rig runs the VNC server and the client on one machine,
so there is no network latency in these numbers. A real link adds a round
trip per frame and per keystroke batch. The channels the rig does not have
(SSH, a shared filesystem, the clipboard on a real desktop) are not measured
here.

    tests/integration/rig.sh start
    python3 benchmark/channels/bench.py 3                      # this checkout
    python3 benchmark/channels/bench.py 3 --repo <old checkout> --out channels_before_v2.json
    tests/integration/rig.sh stop
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import statistics as st
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]

# Matches tests/integration/rig.sh.
TERM_POINT = (300, 700)
TERM_REGION = (0, 640, 904, 148)
PX_POINT = (600, 300)
WORK = Path(os.environ.get("TMPDIR", "/tmp")) / "bf-bench"


def load(repo: Path) -> SimpleNamespace:
    """The channel classes of the checkout being measured."""
    sys.path.insert(0, str(repo / "server" / "src"))
    from bifrost_mcp import colorchan
    from bifrost_mcp.config import Config
    from bifrost_mcp.guard import Guard
    from bifrost_mcp.journal import Journal
    from bifrost_mcp.pixel import PixelChannel
    from bifrost_mcp.session import Session
    from bifrost_mcp.shell import RemoteShell
    from bifrost_mcp.terminal import Terminal
    from bifrost_mcp.vnc import VncLink
    return SimpleNamespace(cc=colorchan, Config=Config, Guard=Guard, Journal=Journal,
                           PixelChannel=PixelChannel, Session=Session,
                           RemoteShell=RemoteShell, Terminal=Terminal, VncLink=VncLink)


def _netlist(n_bytes: int) -> bytes:
    lines, i = [], 0
    while sum(map(len, lines)) < n_bytes:
        lines.append(f"{i:05d} I M{i} pdk_lib/nmos w={1 + i % 9}.{i % 10}u l={1 + i % 4}u "
                     f"nf={i % 16 + 1} | D=d{i} G=g{i} S=s{i} B=VSS\n")
        i += 1
    return "".join(lines).encode()[:n_bytes]


def _psf(n_bytes: int) -> bytes:
    """A table of random floating-point values, as a PSF dump prints them."""
    rng = random.Random(7)
    lines, size = [], 0
    while size < n_bytes:
        line = (f'"vout" {rng.uniform(-1, 1):.9e} "ibias" {rng.uniform(0, 1e-4):.9e} '
                f'"freq" {10 ** rng.uniform(0, 10):.9e}\n')
        lines.append(line)
        size += len(line)
    return "".join(lines).encode()[:n_bytes]


def _binary(n_bytes: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n_bytes)


PAYLOADS = {"netlist text, 2 kB": lambda: _netlist(2000),
            "netlist text, 20 kB": lambda: _netlist(20000),
            "random bytes, 20 kB": lambda: _binary(20000, 1),
            "PSF-style text, 300 kB": lambda: _psf(300000)}


def pixel_plan(has_v2: bool, eight: bool) -> list[dict]:
    """Every configuration to read, defaults first, then what each v2 part adds."""
    plan = []
    for bits in ((8,) if eight else ()) + (4, 2, 1):
        for payload in ("netlist text, 2 kB", "netlist text, 20 kB", "random bytes, 20 kB"):
            plan.append({"bits": bits, "payload": payload, "compress": True, "stream": True})
    plan.append({"bits": 8 if eight else 4, "payload": "PSF-style text, 300 kB",
                 "compress": True, "stream": True})
    if has_v2:
        # The same 20 kB netlist with compression off, then streaming off too.
        plan.append({"bits": 4, "payload": "netlist text, 20 kB", "compress": False,
                     "stream": True})
        plan.append({"bits": 4, "payload": "netlist text, 20 kB", "compress": False,
                     "stream": False})
    if not has_v2:
        for p in plan:
            p["compress"] = p["stream"] = None    # the checkout has neither
    if eight and not any(p["bits"] == 4 and p["payload"].startswith("PSF") for p in plan):
        plan.append({"bits": 4, "payload": "PSF-style text, 300 kB",
                     "compress": True if has_v2 else None, "stream": True if has_v2 else None})
    return plan


def setup(m: SimpleNamespace, repo: Path):
    cfg = m.Config()
    WORK.mkdir(parents=True, exist_ok=True)
    cfg.path = WORK / "config.json"
    cfg.connection.host = "localhost"
    cfg.connection.port = 5901
    cfg.set_point("terminal", *TERM_POINT)
    cfg.set_region("terminal", *TERM_REGION)
    cfg.set_point("pixel", *PX_POINT)
    cfg.safety.actions_per_minute = 100000
    cfg.remote.home = str(WORK / "home")
    link = m.VncLink(cfg, m.Guard(cfg))
    link.connect()
    term = m.Terminal(link, cfg, m.Guard(cfg), m.Journal(WORK / "jt.jsonl"))
    term.prepare()
    pixel = m.PixelChannel(link, cfg, m.Guard(cfg), m.Journal(WORK / "jp.jsonl"),
                           point_name="pixel", region_name="pixel")
    pixel.script = str(repo / "skill" / "ag_px.sh")
    session = m.Session.__new__(m.Session)
    session.cfg, session.link, session.guard = cfg, link, m.Guard(cfg)
    session.journal = m.Journal(WORK / "js.jsonl")
    session.pixel = pixel
    session.locate_pixel_window()
    calibration = pixel.calibrate()
    shell = m.RemoteShell(term, pixel, cfg, m.Guard(cfg), m.Journal(WORK / "jsh.jsonl"))
    return cfg, link, term, pixel, shell, calibration


def _summary(samples: list[dict], size: int) -> dict:
    good = [s for s in samples if s["exact"]]
    secs = [s["seconds"] for s in good]
    out = {"attempts": len(samples), "errors": len(samples) - len(good),
           "error_rate": (len(samples) - len(good)) / len(samples) if samples else None}
    if good:
        out.update(seconds_median=st.median(secs), seconds_min=min(secs),
                   seconds_max=max(secs), bytes_per_s_median=size / st.median(secs))
        if "frames" in good[0]:
            frames = [s["frames"] for s in good]
            out.update(frames=st.median(frames),
                       frames_per_s_median=st.median(frames) / st.median(secs),
                       retries_total=sum(s["retries"] for s in good),
                       bits_used=sorted({s["bits"] for s in good}),
                       wire_bytes=st.median(s["wire_bytes"] for s in good),
                       compressed=any(s["compressed"] for s in good))
    return out


def bench_pixel(m, cfg, pixel, repeats: int, plan: list[dict]) -> list[dict]:
    px = cfg.pixel_channel
    original = (px.bits, getattr(px, "compress", None), getattr(px, "stream", None))
    geom = pixel._geometry()
    results = []
    try:
        for p in plan:
            px.bits = p["bits"]
            if p["compress"] is not None:
                px.compress, px.stream = p["compress"], p["stream"]
            # The short render command a channel calibrated at this depth uses.
            pixel._define_alias(geom.cols, geom.rows, p["bits"])
            data = PAYLOADS[p["payload"]]()
            path = WORK / f"px_{p['bits']}_{len(data)}.bin"
            path.write_bytes(data)
            samples = []
            for _ in range(repeats):
                t0 = time.monotonic()
                try:
                    res = pixel.read_file(str(path), max_frames=255)
                    samples.append({"exact": res.data == data,
                                    "seconds": time.monotonic() - t0,
                                    "frames": res.frames, "retries": res.retries,
                                    "bits": res.bits,
                                    "compressed": bool(getattr(res, "compressed", False)),
                                    "wire_bytes": getattr(res, "wire_bytes", 0) or len(data)})
                except Exception as exc:  # noqa: BLE001 - an error is a result here
                    samples.append({"exact": False, "seconds": time.monotonic() - t0,
                                    "error": f"{type(exc).__name__}: {exc}"[:200]})
            entry = {"channel": "pixel", "bits": p["bits"], "payload": p["payload"],
                     "compress": p["compress"], "stream": p["stream"],
                     "bytes": len(data),
                     "frame_capacity_bytes": m.cc.frame_capacity(geom, p["bits"]),
                     **_summary(samples, len(data)),
                     "error_messages": sorted({s["error"] for s in samples if "error" in s})}
            results.append(entry)
            print(f"pixel {p['bits']} bit, {p['payload']}, compress {p['compress']}, "
                  f"stream {p['stream']}: {entry.get('bytes_per_s_median', 0):,.0f} B/s, "
                  f"{entry.get('frames_per_s_median', 0):.2f} frames/s, "
                  f"errors {entry['errors']}/{entry['attempts']}", flush=True)
    finally:
        px.bits = original[0]
        if original[1] is not None:
            px.compress, px.stream = original[1], original[2]
        pixel._define_alias(geom.cols, geom.rows, px.bits)
    return results


UPLOADS = [  # (payload, bytes, compression, attempts: None = the repeat count)
    ("random bytes", 1000, "none", None),
    ("random bytes", 10000, "none", None),
    ("netlist text", 10000, "auto", None),
    ("random bytes", 50000, "none", 1),
]


def bench_upload(term, repeats: int, only: str = "") -> list[dict]:
    """Time the typed uploads; *only* keeps some, named by the payload's
    initial and size (``r1000,n10000``: the 1 kB random and 10 kB netlist)."""
    keep = {x.strip() for x in only.split(",") if x.strip()}
    results = []
    for kind, size, compress, attempts in UPLOADS:
        if keep and f"{kind[0]}{size}" not in keep:
            continue
        data = _binary(size, size) if kind == "random bytes" else _netlist(size)
        samples = []
        for k in range(attempts or repeats):
            target = WORK / f"up_{kind[0]}{size}_{k}.bin"
            if target.exists():
                target.unlink()
            t0 = time.monotonic()
            try:
                res = term.upload(data, str(target), compress=compress)
                exact = (bool(res.get("verified", False)) and target.exists()
                         and target.read_bytes() == data)
                samples.append({"exact": exact, "seconds": time.monotonic() - t0})
            except Exception as exc:  # noqa: BLE001
                samples.append({"exact": False, "seconds": time.monotonic() - t0,
                                "error": f"{type(exc).__name__}: {exc}"[:200]})
        entry = {"channel": "terminal upload (typed, base64, checksum-verified)",
                 "payload": f"{kind}, {size // 1000} kB", "bytes": size,
                 "compression": "gzip if it helps" if compress == "auto" else "none",
                 **_summary(samples, size)}
        results.append(entry)
        print(f"upload {kind} {size} B ({compress}): "
              f"{entry.get('bytes_per_s_median', 0):.0f} B/s, "
              f"errors {entry['errors']}/{entry['attempts']}", flush=True)
    return results


def bench_shell(shell, repeats: int) -> dict:
    samples = []
    for k in range(repeats):
        t0 = time.monotonic()
        res = shell.run(f"echo bench{k}")
        samples.append({"exact": res.exit_code == 0 and res.stdout == f"bench{k}",
                        "seconds": time.monotonic() - t0})
    entry = {"channel": "remote shell round trip", "payload": "echo, one line",
             **_summary(samples, 1)}
    entry.pop("bytes_per_s_median", None)
    print(f"shell round trip: {entry.get('seconds_median', 0):.2f} s median", flush=True)
    return entry


def environment(repo: Path, has_v2: bool) -> dict:
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                                  check=False).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    xvnc = run(["sh", "-c", "Xvnc -version 2>&1"])
    return {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "commit": run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"]),
            "harness_commit": run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"]),
            "channel": ("v2: streaming, 8-bit cells, compression" if has_v2
                        else "v1: one typed command per frame, at most 4 bits per cell"),
            "python": platform.python_version(), "machine": platform.machine(),
            "cpus": os.cpu_count(),
            "vnc_server": (xvnc.splitlines() or [""])[0][:120],
            "rig": "Xvnc 1280x800x24 and the client on one machine (no network)",
            "pixel_window": "xterm 200x52, DejaVu Sans Mono 7 pt",
            "note": os.environ.get("BENCH_NOTE", "")}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repeats", nargs="?", type=int, default=5)
    ap.add_argument("--repo", default=str(ROOT),
                    help="the checkout whose channel code is measured (default: this one)")
    ap.add_argument("--out", default="channels.json")
    ap.add_argument("--sections", default="pixel,shell,upload")
    ap.add_argument("--uploads", default="",
                    help="only these uploads, e.g. r1000,n10000 (default: all four)")
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    m = load(repo)
    path = ROOT / "benchmark" / "results" / args.out
    sections = args.sections.split(",")
    cfg, link, term, pixel, shell, calibration = setup(m, repo)
    has_v2 = hasattr(cfg.pixel_channel, "stream")
    eight = bool((calibration.get("eight_bit") or {}).get("used"))
    out = {"what": ("live measurements on the integration rig with the server's own "
                    "channel code; loopback, so no network latency is included"),
           "environment": environment(repo, has_v2), "repeats": args.repeats,
           "calibration": {k: calibration[k] for k in ("cols", "rows_used", "bits",
                                                         "bytes_per_frame", "eight_bit")
                           if k in calibration},
           "complete": False}

    def save() -> None:          # after every section: a long run is never all lost
        path.write_text(json.dumps(out, indent=1) + "\n")

    try:
        if "pixel" in sections:
            out["pixel"] = bench_pixel(m, cfg, pixel, args.repeats, pixel_plan(has_v2, eight))
            save()
        if "shell" in sections:
            out["shell"] = bench_shell(shell, max(args.repeats, 10))
            save()
        if "upload" in sections:
            out["upload"] = bench_upload(term, args.repeats, args.uploads)
            out["uploads_selected"] = args.uploads or "all"
        out["complete"] = True
        out["sections"] = sections
        save()
    finally:
        link.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    print(f"wrote {path} ({digest})")


if __name__ == "__main__":
    main()
