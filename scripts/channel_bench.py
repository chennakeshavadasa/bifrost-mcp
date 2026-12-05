"""Measure the VNC pixel channel's throughput on the live test rig.

    tests/integration/rig.sh start
    python scripts/channel_bench.py                       # this checkout, its defaults
    python scripts/channel_bench.py --bits 4 --no-compress --no-stream
    python scripts/channel_bench.py --repo /path/to/an/older/checkout   # a baseline

Calibrates the pixel channel as the integration tests do (Xvnc :1, the
AGENT_PX xterm), then reads files of several kinds and sizes over it and prints
one JSON line per read: bytes, seconds, bytes/s, frames, bytes on the wire, and
whether every byte came back exact. Options the checkout does not have (an
older one without streaming or compression) are simply not set.

The kinds: "netlist" (repetitive text, compresses well), "psf" (a table of
random floating-point values, compresses about 3x), "random" (incompressible).
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--bits", type=int, default=None, help="force a symbol size after calibration")
    ap.add_argument("--no-compress", action="store_true")
    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--sizes", default="20000,100000,300000")
    ap.add_argument("--kinds", default="netlist,psf,random")
    args = ap.parse_args()

    repo = Path(args.repo)
    sys.path.insert(0, str(repo / "server" / "src"))
    from bifrost_mcp.config import Config
    from bifrost_mcp.guard import Guard
    from bifrost_mcp.journal import Journal
    from bifrost_mcp.pixel import PixelChannel
    from bifrost_mcp.session import Session
    from bifrost_mcp.vnc import VncLink

    tmp = Path(tempfile.mkdtemp())
    cfg = Config()
    cfg.path = tmp / "config.json"
    cfg.connection.host, cfg.connection.port = "localhost", 5901
    cfg.set_point("terminal", 300, 700)            # as tests/integration/rig.sh lays out
    cfg.set_region("terminal", 0, 640, 904, 148)
    cfg.set_point("pixel", 600, 300)
    cfg.safety.actions_per_minute = 100000           # an older checkout reads 0 as 1
    cfg.remote.home = "/tmp/bf-rig-home"

    link = VncLink(cfg, Guard(cfg))
    link.connect()
    channel = PixelChannel(link, cfg, Guard(cfg), Journal(tmp / "jp.jsonl"),
                           point_name="pixel", region_name="pixel")
    channel.script = str(repo / "skill" / "ag_px.sh")
    session = Session.__new__(Session)
    session.cfg, session.link, session.guard = cfg, link, Guard(cfg)
    session.journal = Journal(tmp / "js.jsonl")
    session.pixel = channel
    session.locate_pixel_window()
    cal = channel.calibrate()
    print(json.dumps({"calibration": {k: cal[k] for k in ("bits", "bytes_per_frame", "eight_bit")
                                      if k in cal}}), flush=True)
    px = cfg.pixel_channel
    if args.bits:
        px.bits = args.bits
    if hasattr(px, "compress"):
        px.compress = not args.no_compress
    if hasattr(px, "stream"):
        px.stream = not args.no_stream

    rng = random.Random(7)
    netlist = "".join(
        f"I M{i} pdk_lib/nmos w={1 + i % 9}.{i % 10}u l=1u nf={i % 16 + 1} m=1 | "
        f"D=d{i % 37} G=g{i % 11} S=s{i % 5} B=VSS\n" for i in range(20000))
    psf = "".join(f'"vout" {rng.uniform(-1, 1):.9e} "ibias" {rng.uniform(0, 1e-4):.9e} '
                  f'"freq" {10 ** rng.uniform(0, 10):.9e}\n' for _ in range(20000))
    make = {"netlist": lambda n: netlist[:n].encode(), "psf": lambda n: psf[:n].encode(),
            "random": lambda n: rng.randbytes(n)}
    try:
        for kind in args.kinds.split(","):
            for size in (int(s) for s in args.sizes.split(",")):
                data = make[kind](size)
                path = f"/tmp/bf-rig-bench-{kind}-{size}.dat"
                Path(path).write_bytes(data)
                started = time.monotonic()
                result = channel.read_file(path, max_frames=255)
                seconds = time.monotonic() - started
                print(json.dumps({
                    "kind": kind, "bytes": len(data), "seconds": round(seconds, 2),
                    "bytes_per_s": round(len(data) / seconds), "frames": result.frames,
                    "bits": result.bits, "wire_bytes": getattr(result, "wire_bytes", len(data)),
                    "exact": result.data == data}), flush=True)
    finally:
        link.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
