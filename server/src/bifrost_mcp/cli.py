"""A small command line, for the things you want before an agent is involved.

Checking that the dependencies are present, that the SKILL parses, and that
the VNC server answers are all questions worth being able to ask without
starting an MCP host first -- not least in CI.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys

from . import __version__, assets, skillcheck
from .config import Config, default_config_path, env_password


def _doctor() -> int:
    rows: list[tuple[str, bool, str]] = []
    for module in ("vncdotool", "mcp", "PIL", "numpy"):
        try:
            __import__(module)
            rows.append((module, True, "installed"))
        except Exception as exc:  # noqa: BLE001
            rows.append((module, False, str(exc)[:60]))
    try:
        __import__("pytesseract")

        has_binary = bool(shutil.which("tesseract"))
        rows.append(("tesseract", has_binary,
                     "installed" if has_binary else "python package but no binary"))
    except Exception:  # noqa: BLE001
        rows.append(("tesseract", False, "not installed (OCR fallback disabled)"))
    rows.append(("VNC_PASSWORD", env_password() is not None,
                 "set" if env_password() else "not set (fine for a server with no auth)"))
    try:
        assets.skill_dir()
        rows.append(("skill assets", True, str(assets.skill_dir())))
    except Exception as exc:  # noqa: BLE001
        rows.append(("skill assets", False, str(exc)[:60]))

    width = max(len(name) for name, _, _ in rows)
    for name, ok, note in rows:
        print(f"  {'ok ' if ok else 'MISSING'} {name:<{width}}  {note}")
    required = {"vncdotool", "mcp", "PIL", "numpy", "skill assets"}
    missing = [n for n, ok, _ in rows if not ok and n in required]
    if missing:
        print(f"\nmissing required: {', '.join(missing)}")
        return 1
    print("\neverything required is present")
    return 0


def _check() -> int:
    report = skillcheck.check(assets.read_asset("agent.il"))
    print(report.render())
    stripped = assets.strip_skill_comments(assets.read_asset("agent.il"))
    stripped_report = skillcheck.check(stripped)
    print(f"  stripped form: {'ok' if stripped_report.ok else 'FAILED'} "
          f"({len(stripped)} bytes)")
    return 0 if report.ok and stripped_report.ok else 1


def _status(args) -> int:
    cfg = Config.load(args.config)
    print(f"config:   {cfg.path or default_config_path()}")
    print(f"server:   {cfg.connection.host}::{cfg.connection.port}")
    print(f"profile:  {cfg.active_profile or '(none)'}")
    print(f"points:   {', '.join(sorted(cfg.points)) or '(none)'}")
    print(f"regions:  {', '.join(sorted(cfg.regions)) or '(none)'}")
    px = cfg.pixel_channel
    calibrated = bool(px.palette and px.cell_w)
    grid = f"{px.cols}x{px.rows} cells, " if calibrated else ""
    print(f"pixel:    {'calibrated' if calibrated else 'NOT calibrated'} "
          f"({grid}{px.bits} bits per cell)")
    print(f"writes:   {', '.join(cfg.safety.write_libs)} "
          f"(dry_run={cfg.safety.dry_run})")
    return 0


def _profiles(args) -> int:
    print(json.dumps(Config.load(args.config).list_profiles(), indent=2))
    return 0


def _connect(args) -> int:
    from .guard import Guard
    from .vnc import VncLink

    cfg = Config.load(args.config)
    if args.host:
        cfg.connection.host = args.host
    if args.port:
        cfg.connection.port = args.port
    link = VncLink(cfg, Guard(cfg))
    try:
        info = link.connect()
    except Exception as exc:  # noqa: BLE001
        print(f"could not connect: {exc}")
        return 1
    print(json.dumps(info, indent=2))
    link.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bifrost",
        description="Helpers for bifrost-mcp. The MCP server itself is "
                    "started as bifrost-mcp.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", default=None, help="path to config.json")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("doctor", help="check that dependencies are present")
    sub.add_parser("check", help="run the static checks on agent.il")
    sub.add_parser("status", help="show the saved configuration")
    sub.add_parser("profiles", help="list saved machine profiles")
    connect = sub.add_parser("connect", help="connect once and report")
    connect.add_argument("--host")
    connect.add_argument("--port", type=int)

    args = parser.parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    if args.command == "check":
        return _check()
    if args.command == "status":
        return _status(args)
    if args.command == "profiles":
        return _profiles(args)
    if args.command == "connect":
        return _connect(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
