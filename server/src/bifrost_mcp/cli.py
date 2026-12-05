"""A small command line, for the things you want before an agent is involved.

Checking that the dependencies are present, that the SKILL parses, and that
the VNC server answers are all questions worth being able to ask without
starting an MCP host first -- not least in CI.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from . import __version__, assets, skillcheck
from .config import CONFIG_ENV, Config, default_config_path, env_password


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


def _regress(args) -> int:
    """Measure every baselined block again; quiet unless something regressed.

    For a scheduler on the machine that reaches the design server (cron,
    launchd, Task Scheduler): exit 0 and print nothing when nothing
    regressed, exit 1 with the report when something regressed or could not
    be measured, exit 2 when the session could not be started. A nightly
    report that always arrives is one nobody opens.
    """
    if args.config:
        os.environ[CONFIG_ENV] = args.config        # read when the session starts
    try:
        from . import server
        server.vnc_connect()
        out = json.loads(server.run_regressions(
            confirm=True, label=args.label or "", timeout_s=args.timeout,
            poll_s=args.poll))
    except Exception as exc:  # noqa: BLE001
        print(f"bifrost regress: could not run: {type(exc).__name__}: {exc}")
        return 2
    finally:
        try:
            server.SESSION.link.close()
        except Exception:  # noqa: BLE001
            pass
    if out.get("quiet"):
        if args.verbose:
            print(f"nothing regressed ({out.get('held', 0)} block(s) held)")
        return 0
    print(out.get("headline", "regressions"))
    for r in out.get("regressed", []):
        print(f"- {r['block']} ({r['baseline']}): {r['verdict']}")
    for f in out.get("could_not_run", []):
        print(f"- {f['block']}: could not be measured: {f['why']}")
    return 1


def _selftest(args) -> int:
    """Check agent.il against the Virtuoso that is running; save the record.

    For after a Virtuoso or Bifrost update, from the machine that reaches the
    design server, with agent.il already loaded there. Exit 0 when nothing is
    broken on this release, 1 when something is (the record is saved either
    way, and the gate uses it), 2 when the check could not run.
    """
    if args.config:
        os.environ[CONFIG_ENV] = args.config        # read when the session starts
    try:
        from . import server
        server.vnc_connect()
        raw = server.skill_selftest(behaviour=args.behaviour, confirm=args.behaviour,
                                    lib=args.lib)
        out = json.loads(raw)
    except json.JSONDecodeError:
        print(f"bifrost selftest: {raw}")
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"bifrost selftest: could not run: {type(exc).__name__}: {exc}")
        return 2
    finally:
        try:
            server.SESSION.link.close()
        except Exception:  # noqa: BLE001
            pass
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        s = out["summary"]
        print(f"{out['release']}: procedures {s['procedures']}, functions {s['functions']}")
        if isinstance(out.get("behaviour"), list):
            print(f"behaviour checks: {s['probes']}")
        for proc, why in out.get("broken", {}).items():
            print(f"- broken: {proc}: {'; '.join(why['why'])}")
            print(f"  instead: {why['instead']}")
    return 1 if out.get("broken") else 0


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
    regress = sub.add_parser(
        "regress", help="measure baselined blocks again; quiet unless something regressed")
    regress.add_argument("--label", help="only baselines with this label")
    regress.add_argument("--timeout", type=float, default=3600.0,
                         help="seconds to wait for each bench (default 3600)")
    regress.add_argument("--poll", type=float, default=30.0,
                         help="seconds between log checks (default 30)")
    regress.add_argument("--verbose", action="store_true",
                         help="say so when nothing regressed")

    selftest = sub.add_parser(
        "selftest", help="check agent.il against the running Virtuoso and record the result")
    selftest.add_argument("--behaviour", action="store_true",
                          help="also run the writing procedures on two new cells in the "
                               "scratch library (they are left there)")
    selftest.add_argument("--lib", help="the scratch library for --behaviour "
                                        "(default: the first write-allowlisted one)")
    selftest.add_argument("--json", action="store_true", help="print the whole report")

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
    if args.command == "regress":
        return _regress(args)
    if args.command == "selftest":
        return _selftest(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
