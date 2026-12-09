"""The MCP server: every tool the agent can call."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import inspect
import json
import logging
import os
import re
import shlex
import secrets
import subprocess
import time
from typing import Any, Callable

from mcp.server.fastmcp import Context, FastMCP, Image

from . import __version__
from . import dialogs as dialogs_mod
from . import migrate as migrate_mod
from . import regression as regression_mod
from . import sos as sos_mod
from . import transport as transport_mod
from . import licenses as licenses_mod
from . import farm as farm_mod
from . import ciw as ciw_mod
from .ciw import SkillResult, skill_string
from .errors import (CalibrationInvalid, CalibrationMissing, ConnectionLost, NotConnected,
                     PolicyViolation, RateLimited, SkillError, SkillTimeout, StoppedByUser,
                     TypingVerificationFailed, VVError)
from . import manifest as manifest_mod
from . import selftest, skilldocs
from . import transaction as transaction_mod
from . import verify as verify_mod
from .instructions import INSTRUCTIONS
from .psf import check_spec, compare_runs, parse_psf_ascii
from .psf import measure_ac as measure_ac_trace
from .review import ReviewOptions, summarise
from .review import review as run_review
from .audit import build as build_audit
from .audit import write_artifact as write_audit
from .opcheck import check as opcheck_devices
from .opcheck import check_h4 as check_h4_rules
from .opcheck import parse_op_table
from .opcheck import device_roles
from . import smallsignal as smallsignal_mod
from .opcheck import summarise as opcheck_summary
from .corners import summarise_corners as corner_summary
from .corners import vet_spec
from .corners import summarise_monte_carlo as mc_summary
from .ocean import (
    OceanError,
    Run,
    build_measures,
    expand_pvt,
    fmt,
    parse_table,
    render_monte_carlo,
    render_script,
)
from .options import rank_topologies
from .simcheck import check_log as check_run_log
from .sizing import Candidate as SizingCandidate
from .sizing import pareto as rank_pareto
from .sizing import propose as make_proposals
from .sizing import summarise as summarise_proposals
from .sizing import sweep_plan as build_sweep
from .session import Session
from . import gmid, maestro, optimiser, physver, rejection
from . import bayesopt, highsigma, mission, surrogate
from . import remote as remote_paths
from . import tiers as ledger
from .testbench import BenchError, symbol_pins
from .testbench import plan as plan_bench
from .testbench import verify as verify_bench

log = logging.getLogger(__name__)

mcp = FastMCP("bifrost", instructions=INSTRUCTIONS)
SESSION = Session()


def _dump(payload: Any) -> str:
    return json.dumps(payload, indent=2, default=str, ensure_ascii=False)


#: Tools that cannot change a design. Running one leaves the schematic
#: mirror's copies trusted (mirror.py). Every other tool, a write and a SKILL
#: call or shell command of the agent's own included, ends that trust before
#: it runs and after, so the next read checks with Virtuoso first.
MIRROR_KEEPS = frozenset({
    # the session and the screen
    "status", "vnc_screenshot", "list_calibration", "transport_status",
    "journal_tail",
    # reads of the design
    "list_libs", "list_cells", "list_views", "get_schematic", "get_instance",
    "get_hierarchy", "get_symbol", "get_layout", "get_cell_properties",
    "virtuoso_version", "skill_page", "read_output", "cat_file",
    # analysis on the laptop, of those reads
    "analyse_circuit", "review_schematic", "topology_options",
    "manifest_from_schematic", "small_signal", "tx_list", "tx_diff",
    "verification_status", "mission_status",
    # a transaction's snapshot (a checked read) and its staging (no write)
    "tx_begin", "tx_stage",
})


#: Tools that do not wait for the session lock. The stop button has to reach
#: a mission's typing while it types, and stopping a mission only sets its flag.
UNLOCKED = frozenset({"stop", "mission_stop"})
_NO_LOCK = contextlib.nullcontext()


def guarded(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn our exceptions into something the agent can act on.

    functools.wraps matters for more than tidiness here: it sets __wrapped__,
    which is how inspect.signature -- and therefore FastMCP's schema
    generation -- still sees the real parameters. Without it every tool would
    advertise an empty argument schema and silently accept nothing.

    It also keeps the schematic mirror honest: a tool not in MIRROR_KEEPS
    makes every kept copy check with Virtuoso before it is used again.

    And it holds the session lock (SESSION.lock) while the tool runs, so a
    mission's thread, which takes the same lock for each channel step, never
    types or reads in the middle of a tool. An async tool takes no lock: it
    runs on the event loop and must touch no channel.
    """
    keeps = fn.__name__ in MIRROR_KEEPS
    unlocked = fn.__name__ in UNLOCKED

    def failed(exc: Exception) -> str:
        if isinstance(exc, VVError):
            log.warning("%s: %s", fn.__name__, exc)
            return exc.render()
        log.exception("%s failed", fn.__name__)
        return f"[internal_error] {type(exc).__name__}: {exc}"

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            mirror = None if keeps else getattr(SESSION, "mirror", None)
            if mirror is not None:
                mirror.distrust()
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                return failed(exc)
            finally:
                if mirror is not None:
                    mirror.distrust()

        return run_async

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        lock = _NO_LOCK if unlocked else getattr(SESSION, "lock", _NO_LOCK)
        with lock:
            mirror = None if keeps else getattr(SESSION, "mirror", None)
            if mirror is not None:
                mirror.distrust()
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                return failed(exc)
            finally:
                if mirror is not None:
                    mirror.distrust()

    return wrapper


def _result(result: SkillResult, *, note: str = "") -> str:
    return _dump(_payload(result, note=note))


def _payload(result: SkillResult, *, note: str = "") -> dict:
    payload = result.as_dict()
    if note:
        payload["note"] = note
    if not result.exact:
        payload["warning"] = (
            "read via OCR, so these characters are not guaranteed. Do not use "
            "them as the basis for a write; re-read exactly first."
        )
    check = result.verification
    if check is not None and check.status == "MISMATCH":
        payload["warning"] = (
            "THE WRITE DID NOT TAKE THE VALUE YOU ASKED FOR. " + check.detail
        )
    elif check is not None and check.status == "unverified":
        payload["warning"] = (
            "the write could not be confirmed: " + check.detail +
            " Re-read the instance before telling anyone it changed."
        )
    if result.pages > result.page:
        payload["more"] = f"page {result.page} of {result.pages}; use skill_page(n)"
    return payload


# ---------------------------------------------------------------- session
@mcp.tool()
@guarded
def status() -> str:
    """What is connected, calibrated and safe right now, plus the next step."""
    return _dump(SESSION.status())


@mcp.tool()
@guarded
def vnc_connect(host: str | None = None, port: int | None = None) -> str:
    """Attach to the VNC server. The password comes from $VNC_PASSWORD only.

    The session is shared, so the designer's own viewer stays connected and
    they can watch everything that happens.
    """
    info = SESSION.link.connect(host=host, port=port)
    if host or port:
        SESSION.cfg.save()
    return _dump({"connected": info, "next": SESSION.status()["next_step"]})


@mcp.tool()
@guarded
def vnc_reconnect() -> str:
    """Re-establish a dropped link, with backoff. Calibration survives."""
    return _dump(SESSION.link.reconnect())


@mcp.tool()
@guarded
def vnc_disconnect() -> str:
    """Detach from the VNC server. The remote desktop, windows and any loaded
    SKILL are left exactly as they are, so reconnecting resumes where you were."""
    SESSION.link.close()
    return "disconnected"


@mcp.tool()
@guarded
def stop(reason: str = "stopped by the operator") -> str:
    """Halt typing immediately, release every modifier key, stop every mission."""
    SESSION.guard.stop(reason)
    SESSION.link.release_modifiers()
    stopped = [m.name for m in list(SESSION.missions.values())
               if m.state not in mission.ENDED]
    for name in stopped:
        SESSION.missions[name].stop()
    return (f"stopped: {reason}. "
            + (f"Missions stopped: {', '.join(stopped)}. " if stopped else "")
            + "Call resume() before issuing more actions.")


@mcp.tool()
@guarded
def resume() -> str:
    """Clear the stop flag so typing and clicking are allowed again."""
    SESSION.guard.resume()
    return "resumed"


# ------------------------------------------------------------ screen + input
@mcp.tool()
@guarded
def vnc_screenshot(
    region: str | None = None,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
    max_width: int = 1280,
) -> list:
    """Look at the desktop, or at one named region or rectangle.

    The reply says what scale the image was sent at; pass space="image" to
    set_point/set_region to use coordinates read off it directly.
    """
    box = (x, y, w, h) if None not in (x, y, w, h) else None
    data, meta = SESSION.screenshot(region=region, box=box, max_width=max_width)
    return [_dump(meta), Image(data=data, format="png")]


@mcp.tool()
@guarded
def vnc_click(x: int, y: int, button: int = 1, double: bool = False,
              space: str = "screen") -> str:
    """Click on the remote desktop. The fallback for modal dialogs and ADE."""
    px, py = SESSION.to_screen(x, y, space)
    SESSION.link.click(px, py, button=button, double=double)
    return f"clicked ({px}, {py}) button {button}{' twice' if double else ''}"


@mcp.tool()
@guarded
def vnc_type(text: str, enter: bool = False) -> str:
    """Type literal text wherever the focus currently is.

    Prefer skill_run for anything Virtuoso understands: it checksums what it
    sends, which this does not.
    """
    sent = SESSION.link.type_line(text) if enter else SESSION.link.type_text(text)
    return f"typed {sent} characters{' and Return' if enter else ''}"


@mcp.tool()
@guarded
def vnc_key(combo: str) -> str:
    """Send one key or chord, such as 'return', 'esc' or 'ctrl-c'."""
    SESSION.link.press(combo)
    return f"sent {combo}"


# ------------------------------------------------------------- calibration
@mcp.tool()
@guarded
def set_point(name: str, x: int, y: int, space: str = "screen") -> str:
    """Record a named click point: ciw_input, terminal or pixel."""
    px, py = SESSION.to_screen(x, y, space)
    SESSION.cfg.set_point(name, px, py)
    SESSION.cfg.save()
    return _dump({"point": name, "screen": [px, py],
                  "next": SESSION.status()["next_step"]})


@mcp.tool()
@guarded
def set_region(name: str, x: int, y: int, w: int, h: int, space: str = "screen") -> str:
    """Record a named rectangle: pixel, output, terminal or ciw.

    A region that hangs off the edge of the screen is refused: anything drawn
    in the off-screen part cannot be read, and a terminal prints at its bottom
    line, which is exactly the part that would be missing.
    """
    px, py = SESSION.to_screen(x, y, space)
    pw, ph = SESSION.to_screen(w, h, space) if space == "image" else (w, h)
    size = SESSION.link.screen_size()
    if size and (px < 0 or py < 0 or px + pw > size[0] or py + ph > size[1]):
        return (
            f"[calibration_invalid] region {px},{py} {pw}x{ph} does not fit the "
            f"{size[0]}x{size[1]} screen. Move or resize the window first."
        )
    SESSION.cfg.set_region(name, px, py, pw, ph)
    SESSION.cfg.save()
    return _dump({"region": name, "screen": [px, py, pw, ph],
                  "next": SESSION.status()["next_step"]})


@mcp.tool()
@guarded
def list_calibration() -> str:
    """Every point and region currently recorded, and what each is for."""
    from .session import EXPECTED_POINTS, EXPECTED_REGIONS

    return _dump({
        "points": {k: [v.x, v.y] for k, v in SESSION.cfg.points.items()},
        "regions": {k: [v.x, v.y, v.w, v.h] for k, v in SESSION.cfg.regions.items()},
        "expected_points": EXPECTED_POINTS,
        "expected_regions": EXPECTED_REGIONS,
    })


@mcp.tool()
@guarded
def locate_pixel_window() -> str:
    """Find the AGENT_PX window automatically and record its region.

    Makes the window paint a checkerboard nothing else on a Virtuoso desktop
    resembles, then locates it in a full screenshot.
    """
    return _dump(SESSION.locate_pixel_window())


@mcp.tool()
@guarded
def calibrate_pixel_channel(bits: int | None = None) -> str:
    """Learn the cell pitch and palette of the exact read-back channel.

    bits is 4 (16 colours, fastest), 2 or 1. Lower it only if decoding keeps
    failing on an unusual colour scheme.
    """
    return _dump(SESSION.pixel.calibrate(bits=bits))


# ---------------------------------------------------------------- terminal
@mcp.tool()
@guarded
def terminal_prepare(force: bool = False) -> str:
    """Put the remote shell into a known state and inventory its utilities."""
    state = SESSION.terminal.prepare(force=force)
    return _dump({
        "prepared": state.prepared,
        "checksum_algo": state.checksum_algo,
        "capabilities": state.capabilities,
        "note": state.note or "all expected utilities present",
    })


@mcp.tool()
@guarded
def terminal_run(command: str, read_back: bool = True) -> list:
    """Type a shell command into the prepared xterm.

    Output is read by OCR, so treat it as indicative. For an exact read, have
    the command write to a file and call read_remote_file.
    """
    SESSION.terminal.send(command)
    if not read_back:
        return [f"sent: {command}"]
    import time

    time.sleep(1.0)
    image = SESSION.terminal.screenshot()
    text = SESSION.terminal.text()
    return [
        _dump({"sent": command, "ocr_text": text,
               "warning": "OCR output; not exact"}),
        Image(data=SESSION.link.png_bytes(image, 1100), format="png"),
    ]


@mcp.tool()
@guarded
def terminal_upload(local_path: str, remote_path: str, compress: str = "auto") -> str:
    """Type a local file onto the EDA box, verifying every chunk as it lands.

    Goes over SFTP or SCP when SSH is working, and otherwise by typing
    base64 into a heredoc, checksummed after each chunk through the exact
    colour channel and retyped on any mismatch. Either way the file is read
    back and compared before this reports success, so "uploaded" means the
    bytes on that machine are the bytes that were sent.
    """
    with open(os.path.expanduser(local_path), "rb") as handle:
        data = handle.read()
    return _dump(SESSION.put_remote(data, remote_path, compress=compress))


@mcp.tool()
@guarded
def read_remote_file(path: str, max_bytes: int = 200_000) -> str:
    """Read a remote file byte-exactly, over the fastest working transport.

    SFTP when SSH is up, the RFB clipboard when the site forwards cut text,
    and the pixel channel otherwise. The result names which one carried it.
    """
    read = SESSION.read_remote(path, max_bytes=max(max_bytes, 1))
    text = read.text
    truncated = len(text) > max_bytes
    return _dump({
        "path": path,
        **read.as_dict(),
        "text": text[:max_bytes],
        "truncated": truncated,
    })


# ------------------------------------------------------------------- SKILL
@mcp.tool()
@guarded
def skill_bootstrap(strip_comments: bool = True, start_windows: bool = True,
                    reupload: bool = False) -> str:
    """Type ag_px.sh and agent.il onto the box and open the helper windows.

    The first time takes a couple of minutes: the files are typed one
    character at a time. After that, files already on the box with the same
    checksum are kept, so it takes seconds; reupload=true types them anyway.
    Nothing touches Virtuoso itself until load_skill.
    """
    return _dump(SESSION.bootstrap(strip_comments=strip_comments,
                                   start_windows=start_windows,
                                   reupload=reupload))


@mcp.tool()
@guarded
def verify_ciw() -> str:
    """Prove the window at point 'ciw_input' really is Virtuoso's CIW.

    Sends a harmless one-line SKILL probe and checks, from the terminal, that
    it ran. Worth doing before loading anything: SKILL typed into a text
    editor lands in someone's file.
    """
    return _dump(SESSION.verify_ciw())


@mcp.tool()
@guarded
def load_skill(force: bool = False) -> str:
    """Load agent.il into Virtuoso by typing load() into the CIW.

    Verifies first that the window really is the CIW; force=true skips that.
    """
    return _dump(SESSION.load_skill(force=force))


@mcp.tool()
@guarded
def skill_run(expr: str, timeout_s: float = 90.0, all_pages: bool = False) -> str:
    """Evaluate one SKILL expression in the CIW and read the result back.

    The expression is checksummed before it is sent; Virtuoso refuses to
    evaluate anything that arrived damaged.
    """
    result = SESSION.ciw.run(expr, timeout_s=timeout_s)
    if all_pages:
        result = SESSION.ciw.read_all_pages(result)
    return _result(result)


@mcp.tool()
@guarded
def skill_batch(exprs: list[str], timeout_s: float = 90.0) -> str:
    """Evaluate several SKILL expressions that do not depend on each other's answers.

    Each is its own checksummed call with its own status, vetted as skill_run
    vets one, and Virtuoso runs them one after another in the order given.
    Over the SKILL relay (skill_relay) they are sent together, so the batch
    waits about one round trip instead of one per call, and every answer
    comes back whole. Without the relay, once agent.il 1.6.0 is loaded, up
    to 20 at a time are typed as one call (ag_rqMany) with one checksum over
    them all and read in one answer; with an older agent.il they are typed
    one at a time. For calls you can write before seeing any answer: six
    devices' parameters, or four writes, then their read-backs in a second
    batch. At most 100 expressions, and none of ag_page, ag_rq, ag_rqMany;
    timeout_s is the wait for each answer.

    Returns every call's result, in order. One refused expression stops the
    batch before anything is sent. A call the relay delivered and lost the
    answer to may have run, so it is not sent again ([relay_lost]); the same
    holds for calls typed together whose answer was not read
    ([batch_answer_lost]). Calls after a failure are not sent ([not_run]):
    nothing of them ran.
    """
    started = time.monotonic()
    items = SESSION.ciw.run_many(exprs, timeout_s=timeout_s)
    results = []
    for item in items:
        if isinstance(item, SkillResult):
            entry = _payload(item)
            if "more" in entry:
                entry["more"] = (f"pages 1 to {item.page} of {item.pages} came back; later "
                                 "calls of the batch have replaced this answer in Virtuoso, "
                                 "so run it alone with skill_run to read the rest")
        else:
            entry = {"status": item.code, "error": str(item)}
            if item.hint:
                entry["hint"] = item.hint
        results.append(entry)
    return _dump({
        "calls": len(items),
        "ok": sum(isinstance(item, SkillResult) and item.ok for item in items),
        "seconds": round(time.monotonic() - started, 3),
        "results": results,
    })


# -- SKILL API discovery, from the installed documentation ---------------------
_DOCS: dict[str, str] = {}


def _docs_root(doc_root: str | None = None) -> str:
    """The Virtuoso install root whose doc/ holds the SKILL Finder.

    Found once per session: the running Virtuoso's cdsGetInstPath(), then
    every ancestor of `which virtuoso`; whichever has doc/finder/SKILL wins.
    """
    if doc_root:
        _DOCS["root"] = doc_root.rstrip("/")
    if _DOCS.get("root"):
        return _DOCS["root"]
    candidates: list[str] = []
    try:
        inst = SESSION.ciw.run("cdsGetInstPath()")
        found = skilldocs.install_from_skill(inst.text) if inst.ok else None
        if found:
            candidates.append(found)
    except VVError:
        pass
    try:
        which = SESSION.run_command("which virtuoso")
        candidates += skilldocs.roots_from_binary(which.stdout)
    except VVError:
        pass
    if not candidates:
        raise skilldocs.DocsError("cannot tell where Virtuoso is installed: neither "
                                  "cdsGetInstPath() nor `which virtuoso` answered. Give "
                                  "doc_root, the install directory that holds doc/")
    probe = SESSION.run_command(skilldocs.probe_command(list(dict.fromkeys(candidates))))
    root = skilldocs.root_from_probe(probe.stdout)
    if not root:
        raise skilldocs.DocsError(f"no doc/finder/SKILL under {candidates[:4]}: the SKILL "
                                  "documentation may not be installed. Give doc_root if "
                                  "it is somewhere else")
    _DOCS["root"] = root
    return root


@mcp.tool()
@guarded
def skill_doc_info(doc_root: str | None = None) -> str:
    """Where the SKILL documentation is installed, which release, and its layout.

    Call once per session before skill_find, skill_doc or skill_doc_search.
    The documentation installed with this Virtuoso is the ground truth for
    SKILL names and signatures; a model's memory is not, and releases differ.
    Reads only; runs grep, find and ls on the server.
    """
    root = _docs_root(doc_root)
    listing = SESSION.run_command(f"ls -1 {shlex.quote(root)}").stdout
    count = SESSION.run_command(
        f"find {shlex.quote(skilldocs.finder_dir(root))} -type f -name '*.fnd' | wc -l").stdout
    tgf = SESSION.run_command(f"ls -l {shlex.quote(skilldocs.tgf_path(root))} 2>/dev/null").stdout
    per_function = SESSION.run_command(
        f"find {shlex.quote(root + '/doc/skdfref')} -type f -name '*_re_*' | head -n 3").stdout
    return _dump({
        "install_root": root, "doc_root": f"{root}/doc",
        "release": skilldocs.version_from_names(listing + " " + root),
        "finder_files": int(count.split()[0]) if count.split() else 0,
        "page_index": bool(tgf.strip()),
        "page_style": "per-function" if per_function.strip() else "chapter",
        "next": "skill_find(name) for a function's exact syntax; skill_doc(name) "
                "for its page; skill_doc_search(phrase) for a concept",
    })


@mcp.tool()
@guarded
def skill_find(query: str, mode: str = "fuzzy", in_descriptions: bool = False,
               limit: int = 20, doc_root: str | None = None) -> str:
    """Find SKILL functions in the installed SKILL Finder: name, exact syntax, purpose.

    mode: "fuzzy" (name contains it, any case), "exact", "prefix", or
    "regex" (on the name; no "|"). in_descriptions searches the one-line
    descriptions for a phrase instead. The search runs on the server and
    only matches come back. Each result says whether the function is
    defined in the running Virtuoso now (loaded), so a documented function
    from another release is caught before it is called. Use this before any
    SKILL function you have not used in this session.
    """
    root = _docs_root(doc_root)
    try:
        command = skilldocs.find_command(root, query, mode, in_descriptions=in_descriptions,
                                         limit=limit)
    except skilldocs.DocsError as exc:
        return f"[bad_input] {exc}"
    out = SESSION.run_command(command, timeout_s=180.0, max_bytes=200_000)
    entries = skilldocs.rank(skilldocs.parse_entries(out.stdout), query.strip(), mode,
                             in_descriptions)[:max(1, min(int(limit), 200))]
    results = [e.as_dict() for e in entries]
    names = [e.name for e in entries[:10]]
    if names:
        try:
            got = SESSION.ciw.run("strcat(" + " ".join(
                f'if(fboundp(\'{n}) "Y" "N")' for n in names) + ")")
            flags = re.search(r"[YN]+", got.text) if got.ok else None
            if flags and len(flags.group(0)) == len(names):
                for r, f in zip(results, flags.group(0)):
                    r["loaded"] = f == "Y"
        except VVError:
            pass
    return _dump({
        "query": query, "mode": "descriptions" if in_descriptions else mode,
        "found": len(results), "results": results,
        "note": ("nothing matched. Try mode='fuzzy' or 'prefix', a shorter stem, or "
                 "in_descriptions=true before concluding the function does not exist"
                 if not results else
                 "a result with loaded=false is documented but not defined in this "
                 "session: it may need its context loaded, or belong to another release"),
    })


@mcp.tool()
@guarded
def skill_doc(name: str, max_chars: int = 12000, doc_root: str | None = None) -> str:
    """The installed documentation page for one SKILL function, as plain text.

    Arguments, return values and examples, from the page api_more_info.tgf
    points at. A page shared by many functions (older releases) is cut down
    to the part that starts at this function's anchor. Read it before relying
    on what an argument means.
    """
    root = _docs_root(doc_root)
    try:
        name = skilldocs.vet_name(name)
    except skilldocs.DocsError as exc:
        return f"[bad_input] {exc}"
    hit = SESSION.run_command(skilldocs.tgf_command(root, name))
    ref = skilldocs.parse_tgf_line(hit.stdout, name)
    if ref is None:
        return (f"[not_found] no documentation page is indexed for {name}. skill_find("
                f"{name!r}) gives its syntax if the Finder has it")
    locate = skilldocs.locate_command(root, ref)
    path = skilldocs.page_path(root, ref, SESSION.run_command(locate).stdout if locate else "")
    if ref.anchor is None:
        raw = SESSION.read_remote(path, max_bytes=400_000).text
        style = "per-function"
    else:
        line = SESSION.run_command(skilldocs.anchor_line_command(path, ref.anchor)).stdout.strip()
        if not line.isdigit():
            return f"[not_found] the anchor {ref.anchor} for {name} is not in {path}"
        raw = SESSION.run_command(skilldocs.slice_command(path, int(line)),
                                  max_bytes=200_000).stdout
        style = "chapter"
    text = skilldocs.html_to_text(raw, limit=max(1000, min(int(max_chars), 60000)))
    return _dump({"function": name, "page": path, "style": style, "text": text})


@mcp.tool()
@guarded
def skill_doc_search(phrase: str, limit: int = 15, doc_root: str | None = None) -> str:
    """Search every installed Cadence doc set for a phrase: one line per page.

    For a concept rather than a name ("net expression label", "maeRunSimulation
    outputs"). Returns each page's path and the matching line, enough to pick
    the page; skill_doc reads a function's page. Fixed-string, any case.
    """
    root = _docs_root(doc_root)
    try:
        command = skilldocs.search_command(root, phrase, limit)
    except skilldocs.DocsError as exc:
        return f"[bad_input] {exc}"
    out = SESSION.run_command(command, timeout_s=300.0, max_bytes=200_000)
    hits = skilldocs.parse_search(out.stdout, root)
    return _dump({"phrase": phrase, "found": len(hits), "pages": hits,
                  "note": "" if hits else "no page contains that phrase; try fewer words"})


# -- self-validation against the running release --------------------------------
#: Failures that say something about the link or the desktop, not about this
#: Virtuoso: a behaviour check that ends in one of these has no verdict.
_NO_VERDICT = (SkillTimeout, ConnectionLost, NotConnected, StoppedByUser, CalibrationMissing,
               CalibrationInvalid, RateLimited, TypingVerificationFailed)


def _selftest_defined(names: list[str]) -> dict[str, str]:
    """{function: Y|A|N} from the running Virtuoso, in as few calls as fit."""
    found: dict[str, str] = {}
    for batch, expr in selftest.defined_exprs(names):
        try:
            got = SESSION.ciw.run(expr, gated=False)
        except VVError as exc:
            log.info("defined check failed: %s", exc)
            continue
        if got.ok:
            found.update(selftest.parse_defined(got.text, batch))
    return found


def _selftest_docs(names: list[str], doc_root: str | None) -> dict[str, str] | None:
    """{function: syntax} from this release's SKILL Finder, or None if it cannot be read."""
    try:
        root = _docs_root(doc_root)
        out = SESSION.run_command(selftest.docs_command(root, names), timeout_s=300.0,
                                  max_bytes=400_000)
    except VVError as exc:
        log.info("SKILL Finder not read: %s", exc)
        return None
    wanted = set(names)
    found = {e.name: e.syntax for e in skilldocs.parse_entries(out.stdout) if e.name in wanted}
    # Not one entry, not even for car or list: the grep did not reach the
    # Finder, which says nothing about the functions.
    return found or None


def _probe(results: list[dict], name: str, check: Callable[[], tuple[bool, str]]) -> bool | None:
    """Run one behaviour check; True passed, False failed, None no verdict."""
    try:
        ok, detail = check()
    except _NO_VERDICT as exc:
        ok, detail = None, f"no verdict, the link failed: {type(exc).__name__}: {exc}"
    except SkillError as exc:
        ok, detail = (None if "checksum" in str(exc) else False), str(exc)
    except VVError as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    results.append(selftest.probe_result(name, ok, detail))
    return ok


def _skip(results: list[dict], names: list[str], why: str) -> None:
    for name in names:
        results.append(selftest.probe_result(name, None, why))


def _selftest_probes(lib: str) -> tuple[list[dict], list[str]]:
    """Run the writing procedures end to end on two new cells in lib."""
    skill, out = SESSION.skill, []
    stamp = time.strftime("%y%m%d%H%M%S")
    cell, copy = f"bf_selftest_{stamp}", f"bf_selftest_{stamp}_cp"
    plan = manifest_mod.parse(selftest.probe_manifest(lib, cell))
    pins = [p.net for p in plan.pins]

    agent = {"loaded": ""}

    def version():
        r = skill.version_info()
        agent["loaded"] = next((ln.split(None, 1)[1].strip() for ln in r.lines
                                if ln.startswith("AGENT ") and len(ln.split()) > 1), "")
        return bool(r.ok and selftest.release_from(r.lines)), r.text[:200]

    def batch():
        """Three calls in one (ag_rqMany): an answer each, the error kept to its
        own call; then a batch one checksum off must run none of its calls."""
        ciw = SESSION.ciw
        got = ciw.run_batch(["1+2", "car(1)", 'strcat("a" "b")'], timeout_s=60.0,
                            gated=False)
        for r in got:
            if isinstance(r, VVError):
                raise r
        status = [r.status for r in got]
        if status != ["OK", "ERR", "OK"] or got[0].lines != ["3"] or got[2].lines != ['"ab"']:
            return False, (f"three calls in one answered {status}, "
                           f"{[r.lines for r in got]}; expected OK ['3'], ERR, OK ['\"ab\"']")
        ciw.run("bfBatchProbe = nil", gated=False)
        bad = ciw.run_batch(['bfBatchProbe = "ran"', "bfBatchProbe"], timeout_s=60.0,
                            gated=False, corrupt=True)
        refused = all(isinstance(r, SkillError) and "checksum" in str(r) for r in bad)
        after = ciw.run("bfBatchProbe", gated=False)
        if not refused or after.text.strip() != "nil":
            return False, ("a batch sent one checksum off was not refused whole: "
                           f"{[type(r).__name__ for r in bad]}, and bfBatchProbe is then "
                           f"{after.text.strip()[:40]!r}, not nil")
        return True, "three calls in one answered OK, ERR, OK; one checksum off ran none"

    def libraries():
        r = skill.list_libs()
        have = {line.strip() for line in r.lines}
        missing = [n for n in (lib, "analogLib") if n not in have]
        return r.ok and not missing, f"not in this cds.lib: {missing}" if missing else ""

    def own_file():
        r = skill.cat(f"{SESSION.cfg.remote.home}/agent.il", 5)
        return r.ok and "ag_" in r.text, r.text[:120]

    _probe(out, "version", version)
    _probe(out, "file", own_file)
    if ciw_mod.agent_version(agent["loaded"]) < ciw_mod.BATCH_SINCE:
        _skip(out, ["batch"], f"no verdict: agent.il {agent['loaded'] or '(version not read)'} "
                              "is loaded and batches need 1.6.0; skill_load_agent loads it")
    else:
        _probe(out, "batch", batch)
    if not _probe(out, "libraries", libraries):
        _skip(out, ["build", "read", "instance", "set_param", "copy", "check", "save",
                    "symbol", "views", "cells", "properties", "hierarchy", "mirror", "stamp",
                    "transaction"],
              f"no verdict: needs {lib} and analogLib in the cds.lib")
        return out, []

    def build():
        path = f"{SESSION.cfg.remote.home}/cells/{cell}.txt"
        SESSION.put_remote(plan.file_text().encode("ascii"), path)
        built = SESSION.ciw.read_all_pages(skill.make_cell(path, lib, confirm=True))
        return built.status == "OK", " / ".join(built.lines[-4:])

    if not _probe(out, "build", build):
        _skip(out, ["read", "instance", "set_param", "copy", "check", "save", "symbol",
                    "views", "cells", "properties", "hierarchy", "mirror", "stamp",
                    "transaction"],
              "the cell was not built")
        return out, [f"{lib}/{cell}"]

    def read():
        check = manifest_mod.verify(plan, SESSION.read_circuit(lib, cell)[0])
        return check["verified"], "; ".join(check["problems"])

    def instance():
        r = skill.get_instance(lib, cell, "R0")
        v = verify_mod.compare("1k", verify_mod.value_from_getinst(r.lines, "r"))
        return v.ok, v.detail

    def set_param():
        r = skill.set_param(lib, cell, "R0", "r", "2k", confirm=True)
        return r.verification.ok, r.verification.detail or r.text[:200]

    def copy_it():
        before = SESSION.read_circuit(lib, cell)[0]
        r = skill.copy_cell(lib, cell, lib, copy, confirm=True)
        copied = [line for line in r.lines if line.endswith(": copied")]
        if len(copied) < 2:
            return False, " / ".join(r.lines)
        problems = selftest.same_circuit(before, SESSION.read_circuit(lib, copy)[0])
        return not problems, "; ".join(problems)

    def symbol():
        r = skill.get_symbol(lib, cell)
        return r.ok and all(p in r.text for p in pins), r.text[:200]

    def views():
        r = skill.list_views(lib, cell)
        return r.ok and "schematic" in r.text and "symbol" in r.text, r.text[:200]

    def check():
        r = skill.check(lib, cell)
        return r.ok, r.text[:200]

    def save():
        r = skill.check_and_save(lib, cell, confirm=True)
        return r.ok and "saved" in r.text and "FAILED" not in r.text, r.text[:200]

    def cells():
        r = skill.list_cells(lib, cell)
        return r.ok and cell in r.text, r.text[:200]

    def properties():
        r = skill.get_properties(lib, cell)
        return r.ok, r.text[:200]

    def hierarchy():
        r = skill.get_hierarchy(lib, cell)
        return r.ok and cell in r.text, r.text[:200]

    def sync(key: str, inst: str | None, version: int, mode: str) -> SkillResult:
        """One mirror check under a test session's own KEY."""
        names = f"{skill_string(key)} {skill_string(lib)} {skill_string(cell)}"
        expr = (f'ag_instSync({names} {skill_string(inst)} "schematic" {version} '
                f'{skill_string(mode)})' if inst else
                f'ag_schSync({names} "schematic" {version} {skill_string(mode)})')
        return SESSION.ciw.read_all_pages(SESSION.ciw.run(expr, timeout_s=120.0))

    def mirror():
        key = "bfst" + secrets.token_hex(6)
        for inst, plain in (
                (None, SESSION.ciw.read_all_pages(skill.get_schematic(lib, cell))),
                ("R0", SESSION.ciw.read_all_pages(skill.get_instance(lib, cell, "R0")))):
            what = f"instance {inst}" if inst else "the cell"
            first = sync(key, inst, 0, "read")
            if first.lines[:1] != ["MIRROR changed 1 read"] or first.lines[1:] != plain.lines:
                return False, f"the first check of {what} did not send it as a read does: " \
                              f"{first.text[:200]}"
            again = sync(key, inst, 1, "read")
            if again.lines != ["MIRROR same 1 read"]:
                return False, f"{what}, unchanged, did not check as the same: {again.text[:200]}"
        return True, ""

    def stamp_info() -> dict[str, str]:
        r = SESSION.ciw.run(f"ag_stampInfo({skill_string(lib)} {skill_string(cell)})",
                            timeout_s=60.0)
        return dict(line.split(" ", 1) for line in r.lines if " " in line)

    def settled() -> dict[str, str]:
        """Wait for the files to settle (a save just wrote them), at most a few seconds."""
        seen = stamp_info()
        for _ in range(int(seen.get("settle", "5") or 5) + 4):
            if seen.get("stamp") == "t":
                break
            time.sleep(1.0)
            seen = stamp_info()
        return seen

    def stamp():
        seen = settled()
        if seen.get("stamp") != "t":
            return None, ("no verdict: the stamp is not in use on this Virtuoso ("
                          + ", ".join(f"{k} {v}" for k, v in seen.items() if k != "STAMP")
                          + "); every mirror check reads the cell")
        r = SESSION.ciw.run(f'ag_stampSelfTest({skill_string(lib)} {skill_string(cell)} '
                            f'"R0" "r" "3k")', timeout_s=120.0)
        got = dict(line.split(" ", 1) for line in r.lines[1:] if " " in line)
        if r.status != "OK" or got.get("saved") != "t":
            return False, f"the stamp's self-test did not run: {r.text[:200]}"
        if got.get("unsaved_modified") != "t":
            return False, ("a change not yet saved did not set modifiedButNotSaved, so the "
                           "stamp cannot see unsaved changes on this Virtuoso")
        if got.get("unsaved_stamp") != "nil":
            return False, "the stamp was given while a change was unsaved"
        if got.get("saved_modified") != "nil":
            return False, "modifiedButNotSaved stayed set after the save"
        key = "bfst" + secrets.token_hex(6)
        settled()
        first = sync(key, None, 0, "stamp")
        again = sync(key, None, 1, "stamp")
        if first.lines[:1] != ["MIRROR changed 1 read"] or again.lines[:1] not in (
                ["MIRROR same 1 stamp"], ["MIRROR same 1 read"]):
            return False, f"the checks did not answer as they should: {again.text[:200]}"
        if again.lines == ["MIRROR same 1 read"]:
            return None, "no verdict: the stamp did not answer once the files settled"
        skill.set_param(lib, cell, "R0", "r", "4k", confirm=True)
        settled()
        after = sync(key, None, 1, "stamp")
        if after.lines[:1] != ["MIRROR changed 2 read"] or "r=4k" not in after.text:
            return False, f"the stamp hid a saved change: {after.text[:200]}"
        return True, ""

    def values() -> dict[str, str | None]:
        devices = SESSION.read_circuit(lib, cell)[0].devices
        return {"r": devices["R0"].params.get("r"), "c": devices["C0"].params.get("c")}

    def commit(changes, **kw) -> SkillResult:
        """One plan, as tx_commit sends it; the commit's answer."""
        calls = transaction_mod.plan_calls(lib, cell, "schematic", changes, **kw)
        last = SESSION.ciw.run_many(calls, timeout_s=300.0)[-1]
        if isinstance(last, VVError):
            raise last
        return SESSION.ciw.read_all_pages(last)

    def transaction():
        # Virtuoso reads a value read back as the laptop reads it (verify.compare).
        pairs = (("1.2u", "1.2e-06"), ("1.2u", "1200n"), ("1.2u", "1.3u"),
                 ("10.5k", "10500"), ("1meg", "1e6"), ("5", "5V"), ("2p", "2pF"),
                 ("1m", "1"), ("0", "0.0"), ("1e", "1"))
        rule = SESSION.ciw.run("list(" + " ".join(
            f"ag_sameValue({skill_string(a)} {skill_string(b)})" for a, b in pairs) + ")",
            timeout_s=60.0)
        want = "(" + " ".join("t" if verify_mod.compare(a, b).ok else "nil"
                              for a, b in pairs) + ")"
        if " ".join(rule.lines).strip() != want:
            return False, (f"ag_sameValue answered {rule.text[:200]} where the laptop's "
                           f"rule gives {want}")
        was = values()
        if not all(v and transaction_mod.PLAN_VALUE.match(v) for v in was.values()):
            return None, f"no verdict: R0's r and C0's c read {was}, which a plan cannot carry"
        new = {"r": "7k" if verify_mod.compare("6k", was["r"]).ok else "6k",
               "c": "3p" if verify_mod.compare("2p", was["c"]).ok else "2p"}
        head = f"{lib}/{cell}/schematic"
        # A check before this one may have left an edit unsaved: the commit
        # would refuse that (UNSAVED), which says nothing about it.
        skill.check_and_save(lib, cell, confirm=True)
        # Two values in one commit, in two parts: ag_txPlan carries the first.
        done = commit([("R0", "r", new["r"], was["r"]), ("C0", "c", new["c"], was["c"])],
                      part_chars=1)
        if any(line.startswith("UNSAVED") for line in done.lines):
            return None, "no verdict: the cell kept unsaved changes that check_and_save left"
        if done.lines[:1] != [f"TX COMMITTED {head} 2"] or "saved" not in done.lines:
            return False, f"two values were not committed in one call: {done.text[:300]}"
        got = {row["param"]: row["got"] for row in transaction_mod.plan_rows(done)}
        now = values()
        if not all(verify_mod.compare(new[k], now[k]).ok and now[k] == got.get(k)
                   for k in ("r", "c")):
            return False, f"read back after the commit: {now}; its answer said {got}"
        # A plan made against another value writes nothing.
        stale = commit([("R0", "r", "8k", "999k")])
        if stale.lines[:1] != [f"TX REFUSED {head}"] or \
                f"STALE R0 r 999k {now['r']}" not in stale.lines:
            return False, f"a plan made against another value was not refused: {stale.text[:300]}"
        # Counted as not taken (failLast): every value goes back, and is saved.
        back = commit([("R0", "r", "8k", now["r"]), ("C0", "c", "4p", now["c"])],
                      fail_last=True)
        put_back = [row for row in transaction_mod.plan_rows(back) if row["kind"] == "R"]
        if back.status != "OK" or back.lines[:1] != [f"TX ROLLEDBACK {head} 2"] or \
                "saved" not in back.lines or len(put_back) != 2 or \
                any(row["verdict"] != "ok" for row in put_back):
            return False, f"a commit that could not stand was not put back: {back.text[:300]}"
        if values() != now:
            return False, f"after the values were put back the cell reads {values()}, not {now}"
        # And back as the cell began, in one call, as tx_revert does it.
        undo = commit([("R0", "r", was["r"], now["r"]), ("C0", "c", was["c"], now["c"])])
        if undo.lines[:1] != [f"TX COMMITTED {head} 2"] or values() != was:
            return False, f"the values were not put back as they began: {undo.text[:300]}"
        return True, ""

    for name, check_fn in (("read", read), ("instance", instance), ("set_param", set_param),
                           ("copy", copy_it), ("check", check), ("save", save),
                           ("symbol", symbol), ("views", views), ("cells", cells),
                           ("properties", properties), ("hierarchy", hierarchy),
                           ("mirror", mirror), ("stamp", stamp),
                           ("transaction", transaction)):
        _probe(out, name, check_fn)
    return out, [f"{lib}/{cell}", f"{lib}/{copy}"]


def _compat_report(record: dict) -> dict:
    deps, agent_hash, agent_version = selftest.agent_dependencies()
    found = selftest.assess(record, deps, agent_hash)
    functions = record.get("functions", {})
    current = record.get("agent", {}).get("hash") == agent_hash
    payload = {
        "release": record.get("release"),
        "recorded": record.get("when"),
        "agent.il": f"{agent_version} ({agent_hash})" + ("" if current else
                    f"; the record was made with {record.get('agent', {}).get('hash')}"),
        "summary": selftest.summary(found, record),
        "broken": {p: {"why": a["why"], "instead": a["instead"]}
                   for p, a in found.items() if a["state"] == "broken"},
        "at_risk": {p: a["risks"] for p, a in found.items() if a["state"] == "at_risk"},
        "not_defined": {f: e["status"] for f, e in functions.items()
                        if e.get("status") != selftest.DEFINED},
        "argument_warnings": {f: {"documented": e.get("syntax"), "allows": e.get("arity"),
                                  "calls": e["misfits"]}
                              for f, e in functions.items() if e.get("misfits")},
        "behaviour": [{k: p[k] for k in ("name", "ok", "detail") if k in p}
                      for p in record.get("probes", [])] or
                     "not run: skill_selftest(behaviour=true, confirm=true) runs it",
        "documentation": record.get("docs"),
        "gate": ("on: a call to a procedure under 'broken' is refused before it is typed"
                 if SESSION.cfg.safety.skill_gate else
                 "off (safety.skill_gate is false): nothing is refused"),
    }
    if record.get("probe_cells"):
        payload["cells_left"] = (f"{', '.join(record['probe_cells'])} stay in the scratch "
                                 "library: Bifrost never deletes. Remove them when convenient.")
    if not current:
        payload["note"] = ("agent.il has changed since this record: run skill_selftest again "
                           "for an up-to-date one")
    return payload


def _release_note(release: str | None) -> str:
    """What the saved records say about this release, in one line."""
    if not release:
        return "the release could not be read, so no compatibility record applies"
    record = SESSION.cfg.compat.get(release)
    if record is None:
        others = len(SESSION.cfg.compat)
        return ("no compatibility record for this release"
                + (f" ({others} other release(s) have one)" if others else "")
                + ": run skill_selftest before relying on the writing tools")
    gate = SESSION.ciw.gate
    refused = sorted(gate.broken) if gate else []
    return (f"compatibility record of {record.get('when')}: "
            + (f"refused here: {', '.join(refused)}" if refused else "nothing is refused")
            + "; skill_compat has the detail")


@mcp.tool()
@guarded
def skill_selftest(behaviour: bool = False, confirm: bool = False, lib: str | None = None,
                   doc_root: str | None = None) -> str:
    """Check agent.il against the running Virtuoso, and keep the answer for this release.

    Three layers. Defined: one call asks Virtuoso whether each of the
    functions agent.il calls is defined, and the release's SKILL Finder
    settles the ones that are not loaded yet. Documented: each function's
    documented syntax is compared with the arguments agent.il passes at every
    call site. Behaviour (behaviour=true, needs confirm=true): the writing
    procedures run end to end on two new cells in the scratch library (build
    from a manifest, read back, set a parameter, copy, check, save), which
    are left there. The record is saved per release; from then on a call that
    cannot work here is refused before it is typed, and copy_cell rebuilds
    from a manifest if this release cannot copy. Run it once per new release
    and after a Bifrost update.
    """
    deps, agent_hash, agent_version = selftest.agent_dependencies()
    ciw = SESSION.ciw
    release = ciw.learn_release(timeout_s=90.0)
    if not release:
        return ("[not_ready] Virtuoso did not say its release. Is agent.il loaded? "
                "skill_run('ag_ping()') checks.")
    ciw.gate = None                     # the checks must reach every procedure
    previous = SESSION.cfg.compat.get(release) or {}
    probes, cells, note = [], [], ""
    if behaviour:
        if SESSION.cfg.safety.dry_run:
            note = "dry run is on, so the behaviour checks, which write, did not run"
        else:
            lib = lib or (SESSION.cfg.safety.write_libs or ["agent_scratch"])[0]
            SESSION.guard.vet_write_lib(lib)
            SESSION.guard.vet_confirm(
                confirm, f"the behaviour checks, which build two cells in {lib}")
            probes, cells = _selftest_probes(lib)
    names = sorted(deps.external)
    defined = _selftest_defined(names)        # after the probes: they load contexts
    docs = _selftest_docs(names, doc_root)
    record = selftest.make_record(
        release=release, agent_hash=agent_hash, agent_version=agent_version,
        when=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), deps=deps,
        defined=defined, docs=docs, probes=probes, probe_cells=cells)
    if not probes and previous.get("probes") and \
            previous.get("agent", {}).get("hash") == agent_hash:
        # A quick re-check keeps the behaviour evidence it did not redo.
        record["probes"] = previous["probes"]
        record["probe_cells"] = previous.get("probe_cells", [])
        record["probed"] = previous.get("probed", previous.get("when"))
    elif probes:
        record["probed"] = record["when"]
    SESSION.cfg.compat[release] = record
    SESSION.cfg.save()
    ciw.release, ciw.gate = release, selftest.Gate.from_record(record, deps, agent_hash)
    payload = _compat_report(record)
    SESSION.journal.record("skill_selftest", release=release, agent=agent_hash,
                           summary=payload["summary"], broken=sorted(payload["broken"]))
    if not defined:
        payload["warning"] = ("the defined check got no answer, so every function is "
                              "'unchecked'; nothing is refused on that alone")
    if note:
        payload["note"] = note
    payload["next"] = ("tell the designer what is broken on this release and what Bifrost "
                       "will do instead" if payload["broken"] else
                       "nothing is broken; the record is saved for this release")
    return _dump(payload)


@mcp.tool()
@guarded
def skill_compat(release: str | None = None) -> str:
    """What the saved self-test says about a Virtuoso release (default: the one running).

    Reads the saved record without calling Virtuoso: which procedures are
    refused there and why, what is at risk, which functions are not defined,
    and which behaviour checks passed. With no record for the release, lists
    the releases that have one.
    """
    release = release or SESSION.ciw.release
    if release is None and len(SESSION.cfg.compat) == 1:
        release = next(iter(SESSION.cfg.compat))
    record = SESSION.cfg.compat.get(release or "")
    if record is None:
        return _dump({
            "release": release,
            "records": {r: {"recorded": v.get("when"), "agent": v.get("agent")}
                        for r, v in SESSION.cfg.compat.items()},
            "note": ("no record for this release; skill_selftest makes one" if release else
                     "which release is running is not known yet; virtuoso_version says"),
        })
    return _dump(_compat_report(record))


@mcp.tool()
@guarded
def skill_page(n: int) -> str:
    """Fetch page n of the result already sitting in Virtuoso's memory."""
    return _result(SESSION.ciw.page(int(n)))


@mcp.tool()
@guarded
def read_output() -> str:
    """Re-read Virtuoso's output file exactly, without evaluating anything.
    Useful after a timeout, to see what the last call actually produced."""
    result = SESSION.read_remote(SESSION.cfg.remote.out_file)
    return _dump({"exact": True, "read_via": result.transport, "text": result.text})


# -------------------------------------------------------- high-level verbs
@mcp.tool()
@guarded
def list_libs(pattern: str | None = None) -> str:
    """List every library visible in the current cds.lib, optionally filtered."""
    return _result(SESSION.skill.list_libs(pattern))


@mcp.tool()
@guarded
def list_cells(lib: str, pattern: str | None = None) -> str:
    """Cells in a library, optionally filtered by a regular expression."""
    return _result(SESSION.skill.list_cells(lib, pattern))


@mcp.tool()
@guarded
def list_views(lib: str, cell: str) -> str:
    """List the views of one cell: schematic, symbol, layout, veriloga and so on."""
    return _result(SESSION.skill.list_views(lib, cell))


@mcp.tool()
@guarded
def get_schematic(lib: str, cell: str, view: str = "schematic",
                  all_pages: bool = True, fresh: bool = False) -> str:
    """Dump a schematic: one line per instance, with parameters and nets.

    Read whole (all_pages), the cell is kept in the schematic mirror and
    answered from that copy, with no call to Virtuoso, while its last check
    is under mirror.trust_s seconds old (10 by default) and no tool that
    could change a design has run since; otherwise one short call checks it
    first. The "mirror" field says which, and how old the check is. Pass
    fresh=true to check now, e.g. after the designer says they changed it;
    the check then reads the cell rather than trusting its change stamp.
    """
    if all_pages:
        return _result(SESSION.mirror.read(lib, cell, view, fresh=fresh))
    return _result(SESSION.skill.get_schematic(lib, cell, view))


@mcp.tool()
@guarded
def get_instance(lib: str, cell: str, inst: str, view: str = "schematic",
                 fresh: bool = False) -> str:
    """Every CDF parameter of one instance, not just the whitelisted ones that
    appear in a schematic dump. Use this before changing anything.

    Kept in the schematic mirror as get_schematic's reads are: answered from
    the copy, with no call to Virtuoso, while its last check is under
    mirror.trust_s seconds old and no tool that could change a design has
    run since; otherwise one short call checks it first. The "mirror" field
    says which. Pass fresh=true to check now; the check then reads the cell.
    """
    return _result(SESSION.mirror.read_instance(lib, cell, inst, view, fresh=fresh))


@mcp.tool()
@guarded
def cat_file(path: str, max_lines: int = 2000) -> str:
    """Read a remote text file through Virtuoso: logs, OCEAN output, PSF ascii."""
    return _result(SESSION.skill.cat(path, max_lines))


@mcp.tool()
@guarded
def check_schematic(lib: str, cell: str, view: str = "schematic") -> str:
    """Run schCheck on a cellview and report what it found, without saving."""
    return _result(SESSION.skill.check(lib, cell, view))


@mcp.tool()
@guarded
def copy_cell(src_lib: str, src_cell: str, dst_lib: str,
              dst_cell: str | None = None, confirm: bool = False) -> str:
    """Copy schematic and symbol into a scratch library so edits are safe.

    Where this Virtuoso cannot copy (its compatibility record says
    dbCopyCellView does not work, or the copy fails), the copy is rebuilt
    from a manifest instead: the same devices, parameters, connections and
    pins, read back and compared, on a sheet laid out afresh.
    """
    gate = SESSION.ciw.gate
    if gate is not None and "ag_copyCell" in gate.broken:
        return _copy_by_rebuild(src_lib, src_cell, dst_lib, dst_cell, confirm,
                                "; ".join(gate.broken["ag_copyCell"].get("why", [])))
    result = SESSION.skill.copy_cell(src_lib, src_cell, dst_lib, dst_cell, confirm=confirm)
    if result.status == "OK" and "schematic: FAILED" in result.lines:
        return _copy_by_rebuild(src_lib, src_cell, dst_lib, dst_cell, confirm,
                                "dbCopyCellView failed on the schematic",
                                symbol="symbol: copied" not in result.lines, first=result)
    return _result(result)


def _copy_by_rebuild(src_lib: str, src_cell: str, dst_lib: str, dst_cell: str | None,
                     confirm: bool, why: str, *, symbol: bool = True,
                     first: SkillResult | None = None) -> str:
    """copy_cell by another road: read the schematic, rebuild it from a manifest."""
    SESSION.guard.vet_write_lib(dst_lib)
    SESSION.guard.vet_confirm(confirm, f"copy_cell into {dst_lib}")
    manifest, _circuit = _manifest_of(src_lib, src_cell, dst_lib, dst_cell or src_cell)
    manifest["symbol"] = bool(manifest["symbol"] and symbol)
    try:
        plan = manifest_mod.parse(manifest)
    except manifest_mod.ManifestError as exc:
        return f"[copy_failed] this Virtuoso cannot copy ({why}), and the schematic cannot " \
               f"be rebuilt from a manifest either: {exc}"
    payload = _build_plan(plan)
    payload["copied_by"] = (f"rebuilding from a manifest, because {why}. Devices, parameters, "
                            "connections and pins are the original's (compared below); the "
                            "drawing is new: positions, wire routes and notes are not copied")
    if first is not None:
        payload["first_attempt"] = first.lines
    return _dump(payload)


@mcp.tool()
@guarded
def set_param(lib: str, cell: str, inst: str, param: str, value: str,
              view: str = "schematic", confirm: bool = False,
              readback: bool = True) -> str:
    """Set one CDF parameter, run its callback, check, save and verify.

    The value is read back from the database afterwards and compared with what
    was asked for, because a CDF callback can clamp or override it. Refused
    outside the write allowlist. Say what will change before you set
    confirm=true.
    """
    return _result(
        SESSION.skill.set_param(lib, cell, inst, param, value, view,
                                confirm=confirm, readback=readback),
        note="read the schCheck line and the verification before reporting success",
    )


@mcp.tool()
@guarded
def check_and_save(lib: str, cell: str, view: str = "schematic",
                   confirm: bool = False) -> str:
    """Run schCheck and save the cellview."""
    return _result(SESSION.skill.check_and_save(lib, cell, view, confirm=confirm))


@mcp.tool()
@guarded
def run_ocean(script_path: str, log_file: str | None = None,
              confirm: bool = False) -> str:
    """Start an OCEAN simulation detached, so the CIW stays usable."""
    return _result(SESSION.skill.run_ocean(script_path, log_file, confirm=confirm),
                   note="poll the log with cat_file; it ends with AG_OCEAN_DONE")


# ------------------------------------------------------------------ policy
@mcp.tool()
@guarded
def set_write_libs(libs: list[str], confirm: bool = False) -> str:
    """Replace the list of libraries that may be modified.

    Widening this to a production or PDK library is a decision for the designer,
    not for you.
    """
    SESSION.guard.vet_confirm(confirm, "changing the write allowlist")
    SESSION.cfg.safety.write_libs = list(libs)
    SESSION.cfg.save()
    SESSION.journal.record("write_libs", libs=list(libs))
    expr = "ag_setWriteLibs(list(" + " ".join(f'"{lib}"' for lib in libs) + "))"
    note = "allowlist updated locally"
    try:
        SESSION.ciw.run(expr)
        note = "allowlist updated locally and in Virtuoso"
    except VVError as exc:
        note = f"updated locally; Virtuoso not updated ({exc})"
    return _dump({"write_libs": SESSION.cfg.safety.write_libs, "note": note})


# -- node migration ---------------------------------------------------------
@mcp.tool()
@guarded
def register_migration_hook(name: str, command: str,
                            description: str = "") -> str:
    """Register the porting command this company already uses.

    Most teams that port between nodes have scripts written over years
    against their own kits and conventions. Those are not the problem worth
    solving and replacing them would be a bad trade -- a new porting tool has
    to earn trust the existing one already has.

    So give the command, with placeholders, and this runs it and checks what
    it did. Placeholders: {src_lib} {src_cell} {src_view} {dst_lib}
    {dst_cell} {dst_view} {src_pdk} {dst_pdk} {workdir}. Every value is
    quoted when substituted. A placeholder this tool does not fill is
    refused rather than expanded to nothing, which is how a script ends up
    running against the wrong library.
    """
    hook = migrate_mod.Hook(name=name, template=command, description=description)
    try:
        hook.validate()
    except migrate_mod.MigrationError as exc:
        return _dump({"registered": False, "reason": str(exc)})
    SESSION.hooks[name] = hook
    return _dump({"registered": True, **hook.as_dict(),
                  "note": "nothing is assumed about what this does. It is the "
                          "designer's flow; this observes it."})


@mcp.tool()
def list_migration_hooks() -> str:
    """The porting commands registered in this session."""
    return _dump({"hooks": [h.as_dict() for h in SESSION.hooks.values()]})


@mcp.tool()
@guarded
def migrate_cell(hook: str, src_lib: str, src_cell: str, dst_lib: str,
                 dst_cell: str = "", src_view: str = "schematic",
                 dst_view: str = "schematic", src_pdk: str = "",
                 dst_pdk: str = "", workdir: str = "",
                 confirm: bool = False) -> str:
    """Run the registered porting hook, then check the circuit survived it.

    Device **sizes** are expected to change -- that is what porting is. What
    is not expected to change is the structure: the same devices, pairs that
    are still matched pairs, mirrors with the ratios they were designed to
    have. Widths snap to a grid on a new node, and a 1:4 mirror built from
    unit devices can come back as 1:3.97, which matches far worse than the
    number suggests.

    The report ends with what still has to be done. A port is not finished
    when the schematic exists on the new node: the ledger for the target
    starts empty, and correctly so, because evidence gathered on one process
    says nothing about another.
    """
    registered = SESSION.hooks.get(hook)
    if registered is None:
        return _dump({"migrated": False,
                      "reason": f"no hook named {hook!r}",
                      "known": sorted(SESSION.hooks)})

    source, _ = SESSION.read_circuit(src_lib, src_cell, src_view)
    before = migrate_mod.fingerprint(source)

    try:
        command = registered.render(
            src_lib=src_lib, src_cell=src_cell, src_view=src_view,
            dst_lib=dst_lib, dst_cell=dst_cell or src_cell, dst_view=dst_view,
            src_pdk=src_pdk, dst_pdk=dst_pdk,
            workdir=workdir or SESSION.cfg.remote.home)
    except migrate_mod.MigrationError as exc:
        return _dump({"migrated": False, "reason": str(exc)})

    SESSION.guard.vet_confirm(confirm, f"running the porting hook {hook!r}")
    run = SESSION.run_command(command, confirm=True, timeout_s=1800.0)

    ported, _ = SESSION.read_circuit(dst_lib, dst_cell or src_cell, dst_view)
    after = migrate_mod.fingerprint(ported)
    target = f"{dst_lib}/{dst_cell or src_cell}"

    return _dump({
        "migrated": run.exit_code == 0,
        "hook": hook,
        "command": command,
        "exit_code": run.exit_code,
        "output": run.stdout[:4000],
        **migrate_mod.compare(before, after),
        "still_to_do": migrate_mod.whats_next(target),
    })


# -- regression testing -----------------------------------------------------
@mcp.tool()
@guarded
def save_baseline(block: str, measurements: dict, label: str = "golden",
                  spec: dict | None = None, bench: str = "",
                  note: str = "", script: str = "", table: str = "") -> str:
    """Remember what a block measured, so a later run can be compared with it.

    Take one when a block is verified and you are happy with it. The design
    it was measured on is recorded alongside the numbers, which is what later
    lets a comparison say *which device change* caused a metric to move
    rather than only that it moved.

    Give script and table, the OCEAN script that produced these numbers and
    the results table it writes (both on the design server, as
    testbench_script returned them), and run_regressions can measure the
    block again unattended, overnight.

    Software teams would not work a day without this. Analog teams find out
    three weeks later that the fix which bought 6 dB of gain cost 8 degrees
    of phase margin.
    """
    design = {}
    if "/" in block:
        lib, cell = block.split("/", 1)
        try:
            design = regression_mod_design(lib, cell)
        except VVError as exc:
            note = (note + " " if note else "") + f"(design not captured: {exc})"

    regression_mod.record(SESSION.journal, regression_mod.Baseline(
        block=block, label=label, measurements=measurements,
        spec=spec or {}, design=design, bench=bench,
        when=regression_mod.now(), note=note, script=script, table=table))
    return _dump({
        "saved": True, "block": block, "label": label,
        "metrics": sorted(measurements), "devices_recorded": len(design),
        "rerunnable": bool(script and table),
        "note": ("the design was recorded with the numbers, so a later "
                 "comparison can name the change that moved them"),
    })


@mcp.tool()
def list_baselines(block: str | None = None) -> str:
    """Which baselines exist, for which blocks, taken when."""
    found = regression_mod.baselines_from_journal(SESSION.journal)
    if block:
        found = [b for b in found if b.block == block]
    return _dump({"baselines": [
        {"block": b.block, "label": b.label, "when": b.when,
         "metrics": sorted(b.measurements), "note": b.note} for b in found]})


@mcp.tool()
def check_regression(block: str, measurements: dict, label: str = "",
                     spec: dict | None = None,
                     noise_pct: float = 0.5) -> str:
    """Compare a run against its baseline and say what moved, and why.

    Separates the handful of changes that matter from three things that do
    not: simulator noise below `noise_pct`, problems that were already
    outside spec in the baseline, and improvements.

    A metric that degraded but is **still inside spec** is reported, and is
    usually the most valuable line in the report: that is margin being spent
    quietly, which is exactly what nobody notices until tape-out.

    A metric the baseline measured and this run did not is treated as a
    failure, not a pass. A measure that errored leaves a run looking clean.
    """
    baselines = regression_mod.baselines_from_journal(SESSION.journal)
    baseline = regression_mod.latest(baselines, block, label)
    if baseline is None:
        return _dump({
            "compared": False,
            "reason": f"no baseline for {block}"
                      + (f" with label {label!r}" if label else "")
                      + ". Take one with save_baseline when the block is "
                        "verified and you are happy with it.",
            "known": sorted({b.block for b in baselines}),
        })

    design_now = {}
    if "/" in block:
        lib, cell = block.split("/", 1)
        try:
            design_now = regression_mod_design(lib, cell)
        except VVError:
            design_now = {}

    return _dump(regression_mod.compare(
        baseline, measurements, design_now=design_now or None,
        noise=max(0.0, noise_pct) / 100.0, spec=spec))


@mcp.tool()
@guarded
def run_regressions(confirm: bool = False, label: str = "",
                    timeout_s: float = 3600.0, poll_s: float = 30.0,
                    noise_pct: float = 0.5) -> str:
    """Measure every baselined block again and report only what regressed.

    For each block's latest baseline that names its script and table
    (save_baseline): start the OCEAN script, wait for its log to end with
    AG_OCEAN_DONE (up to timeout_s per bench), read the table exactly and
    compare as check_regression does. The answer lists what regressed and
    what could not be measured; a block that merely held its numbers is
    counted, not listed. Nothing regressed and nothing failed: quiet is true,
    and an overnight run (bifrost regress) prints nothing. Needs
    confirm=true: it starts simulations on shared licences.
    """
    SESSION.guard.vet_confirm(confirm, "run_regressions")
    found = regression_mod.current(regression_mod.baselines_from_journal(SESSION.journal), label)
    runnable = [b for b in found if b.rerunnable]
    regressed, failed, held = [], [], []
    for b in runnable:
        log = b.script[:-4] + ".regress.log" if b.script.endswith(".ocn") else b.script + ".regress.log"
        where = f"{b.block} ({b.label})"
        try:
            started = SESSION.skill.run_ocean(b.script, log, confirm=True)
            if getattr(started, "ok", True) is False:
                failed.append({"block": where, "why": f"could not start {b.script}: "
                                                      f"{getattr(started, 'error', '')}"})
                continue
            done = _wait_for_done(log, timeout_s, poll_s)
            if not done:
                failed.append({"block": where, "why": f"{b.script} did not finish within "
                                                      f"{timeout_s:.0f} s; see {log}"})
                continue
            table = parse_table(SESSION.read_remote(b.table).text)
        except _FARM_PASS:
            raise
        except (VVError, OSError) as exc:
            failed.append({"block": where, "why": f"{type(exc).__name__}: {exc}"})
            continue
        now_measured = regression_mod.measured(table)
        if not now_measured:
            failed.append({"block": where, "why": f"no completed row in {b.table}"})
            continue
        design_now = {}
        if "/" in b.block:
            try:
                design_now = regression_mod_design(*b.block.split("/", 1))
            except VVError:
                design_now = {}
        result = regression_mod.compare(b, now_measured, design_now=design_now or None,
                                        noise=max(0.0, noise_pct) / 100.0)
        if result["regressed"]:
            regressed.append(result)
        else:
            held.append(where)
    skipped = [f"{b.block} ({b.label})" for b in found if not b.rerunnable]
    quiet = not regressed and not failed
    SESSION.journal.record("regression_run", regressed=len(regressed), failed=len(failed),
                           held=len(held), skipped=len(skipped))
    return _dump({
        "quiet": quiet,
        "headline": ("nothing regressed" if quiet else
                     f"{len(regressed)} block(s) regressed, {len(failed)} could not be "
                     f"measured, {len(held)} held"),
        "regressed": regressed, "could_not_run": failed, "held": len(held),
        "not_rerunnable": skipped,
    })


def _wait_for_done(log: str, timeout_s: float, poll_s: float) -> bool:
    """Has the OCEAN log ended with AG_OCEAN_DONE within timeout_s?"""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        SESSION.guard.check_stop()
        try:
            if "AG_OCEAN_DONE" in SESSION.read_remote(log).text:
                return True
        except (VVError, OSError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.0, poll_s))


def regression_mod_design(lib: str, cell: str) -> dict:
    """Every instance's parameters, as the fingerprint of a design state."""
    result = SESSION.skill.get_schematic(lib, cell)
    data = result.data if hasattr(result, "data") else None
    if not isinstance(data, dict):
        return {}
    out = {}
    for inst in data.get("instances", []) or []:
        name = inst.get("name")
        if name:
            out[name] = {k: v for k, v in (inst.get("params") or {}).items()}
    return out


# -- SOS version control ----------------------------------------------------
def _sos_state(path: str):
    """Read one object's state back from SOS. Returns None if it cannot."""
    probe = SESSION.run_command(sos_mod.status_command(
        SESSION.cfg.sos.command, path), timeout_s=120.0)
    found = sos_mod.parse_status(probe.stdout)
    return next((s for s in found if s.path.endswith(path.split("/")[-1])),
                found[0] if found else None)


@mcp.tool()
def sos_status(path: str, recursive: bool = False) -> str:
    """What SOS says about an object: checked out, up to date, stale, by whom.

    Read this before editing anything under version control. Editing a
    cellview that somebody else holds is work that will have to be redone,
    and the only moment it is cheap to find out is before starting.
    """
    probe = SESSION.run_command(
        sos_mod.status_command(SESSION.cfg.sos.command, path, recursive),
        timeout_s=180.0)
    found = sos_mod.parse_status(probe.stdout)
    if not found and probe.exit_code != 0:
        return _dump({
            "available": False,
            "note": ("sos did not run"
                     + (f": {probe.stdout.strip()[:200]}" if probe.stdout.strip()
                        else "")
                     + ". Set sos.command if this site wraps it in a script."),
        })
    return _dump({
        "available": True,
        "objects": [s.as_dict() for s in found],
        "raw_lines": len(probe.stdout.splitlines()),
    })


@mcp.tool()
@guarded
def sos_checkout(path: str, comment: str = "", confirm: bool = False,
                 dry_run: bool = True) -> str:
    """Check an object out of SOS, then read back whether it really happened.

    Dry run by default: `-dryrun` is passed to SOS itself, so what comes back
    is what SOS says it would do rather than a guess made here.

    **The exit code is not the state.** `sos co` can return zero having done
    nothing useful -- already held by somebody else, a stale cache, a link
    present without the lock behind it. So the state is re-read afterwards
    and this reports what is true, not what the command claimed.
    """
    before = _sos_state(path)
    if before and before.checked_out and before.holder:
        return _dump({
            "checked_out": False, "before": before.as_dict(),
            "reason": f"already held by {before.holder}. Ask them before "
                      "taking it; two people editing one cellview is work "
                      "that gets thrown away.",
        })

    if not dry_run:
        SESSION.guard.vet_confirm(confirm, f"checking out {path}")
    result = SESSION.run_command(
        sos_mod.checkout_command(SESSION.cfg.sos.command, path,
                                 dry_run=dry_run, comment=comment),
        confirm=True, timeout_s=300.0)
    if dry_run:
        return _dump({"dry_run": True, "sos_says": result.stdout[:4000],
                      "before": before.as_dict() if before else None})

    after = _sos_state(path)
    ok, note = sos_mod.confirm_transition(before, after, "checked_out")
    return _dump({
        "checked_out": ok, "verified": ok, "note": note,
        "before": before.as_dict() if before else None,
        "after": after.as_dict() if after else None,
        "exit_code": result.exit_code,
    })


@mcp.tool()
@guarded
def sos_checkin(path: str, comment: str, confirm: bool = False,
                dry_run: bool = True) -> str:
    """Check an object back in. Never automatic, and never without a comment.

    Checking in says the work is finished. That is the designer's statement
    to make, so this needs explicit confirmation and a comment that means
    something -- "wip" is refused. Six months on, the history is the only
    record of why a device changed.

    As with checkout, the state is read back afterwards rather than trusted.
    """
    if SESSION.cfg.sos.require_real_comments:
        try:
            sos_mod.vet_comment(comment)
        except ValueError as exc:
            return _dump({"checked_in": False, "reason": str(exc)})

    before = _sos_state(path)
    if before and before.state not in sos_mod.CHECKINABLE:
        return _dump({
            "checked_in": False, "before": before.as_dict(),
            "reason": f"{path} is {before.state.replace('_', ' ')}; there is "
                      "nothing checked out to check in.",
        })

    if not dry_run:
        SESSION.guard.vet_confirm(confirm, f"checking in {path}")
    result = SESSION.run_command(
        sos_mod.checkin_command(SESSION.cfg.sos.command, path, comment,
                                dry_run=dry_run),
        confirm=True, timeout_s=300.0)
    if dry_run:
        return _dump({"dry_run": True, "sos_says": result.stdout[:4000],
                      "before": before.as_dict() if before else None})

    after = _sos_state(path)
    ok, note = sos_mod.confirm_transition(before, after, "up_to_date")
    return _dump({
        "checked_in": ok, "verified": ok, "note": note,
        "comment": comment,
        "after": after.as_dict() if after else None,
        "exit_code": result.exit_code,
    })


@mcp.tool()
def transport_status() -> str:
    """Which channels this session has, and which one serves what.

    The capabilities are the same on every transport -- run a command, read a
    file, write a file -- and so are the guarantees: writes are verified by
    reading them back, reads pass the PDK boundary, the stop flag and rate
    limit apply. Only the speed differs.

    This reports what has been measured. It does not probe; call
    probe_transports for that.
    """
    return _dump(SESSION.transports.report())


@mcp.tool()
@guarded
def skill_relay(action: str = "status", confirm: bool = False) -> str:
    """SKILL over SSH with nothing listening on the design server: start, stop, status.

    start (needs confirm=true and a working SSH login, or the TCP relay where
    SSH is closed): puts ag_relay.sh on the server, has Virtuoso start it as
    its own child (ag_relayStart, typed once), and keeps one channel open to
    it. From then on every SKILL call goes through it: the same checksummed
    ag_rq line that would have been typed, evaluated the same way, with every
    line of the answer back at once, in one round trip. A call that never
    reached Virtuoso is typed instead; one that reached it and lost its answer
    is not typed again, since it may have run. The helper makes two named
    pipes in ~/.bifrost/relay that only this account can open; over SSH no
    port is opened and no socket listens. stop closes the channel and ends
    the helper; status says whether it is carrying calls.
    """
    from . import assets
    relay = SESSION.relay
    if action == "status":
        return _dump(relay.status())
    if action == "stop":
        relay.close()
        try:
            out = SESSION.ciw.run("ag_relayStop()", timeout_s=30.0)
            stopped = out.text
        except VVError as exc:
            stopped = f"could not tell Virtuoso to stop it: {exc}"
        return _dump({"running": False, "virtuoso": stopped})
    if action != "start":
        return "[bad_input] action is start, stop or status"
    SESSION.guard.vet_confirm(confirm, "starting the SKILL relay, a helper process "
                                       "inside Virtuoso")
    home = SESSION.cfg.remote.home
    carrier = "ssh"
    try:
        SESSION.ssh.connect()
    except VVError as exc:
        if not SESSION.tcp.reconnect():
            return (f"[ssh_unavailable] the relay needs an SSH login to the design server "
                    f"({exc}), or the TCP relay where SSH is closed: configure_ssh, or "
                    "tcp_relay('start', confirm=true), first. Until then SKILL is typed, "
                    "as before")
        carrier = "tcp"
    relay.close()
    upload = SESSION.put_remote(assets.read_asset("ag_relay.sh").encode("ascii"),
                                f"{home}/ag_relay.sh")
    started = SESSION.ciw.run("ag_relayStart()", timeout_s=60.0)
    if not started.ok:
        return _dump({"running": False, "virtuoso": started.lines,
                      "note": "Virtuoso could not start the helper; SKILL is typed, as before"})
    deadline = time.monotonic() + 10.0
    last = ""
    while time.monotonic() < deadline:
        if carrier == "tcp":
            stream, how = SESSION.tcp.skill_stream(), "tcp relay, TLS"
        else:
            stream, how = SESSION.ssh.open_stream(f"sh {home}/ag_relay.sh bridge")
            how = f"ssh, {how}"
        try:
            relay.attach(stream, how)
            break
        except VVError as exc:        # the helper is still making its pipes
            last = str(exc)
            time.sleep(0.5)
    if not relay.ready:
        return _dump({"running": False, "note": last or "the bridge did not answer"})
    ping = SESSION.ciw.run("ag_ping()")
    SESSION.journal.record("relay_started", how=relay.how, ping_s=ping.seconds)
    return _dump({"running": relay.ready, "how": relay.how,
                  "upload_verified": bool(upload.get("verified", True)),
                  "ping": {"read_via": ping.source, "seconds": ping.seconds,
                           "lines": ping.lines},
                  "note": "every SKILL call now goes through the relay; a call it cannot "
                          "carry is typed instead"})


@mcp.tool()
@guarded
def tcp_relay(action: str = "status", host: str = "", port: int = 0,
              idle_minutes: float = 10.0, confirm: bool = False) -> str:
    """A fast channel where SSH is closed but the network is open: start, stop, status.

    The one Bifrost channel that listens on a port, so it is off until asked
    for. start (needs confirm=true) types ag_tcp.py onto the design server
    through the VNC terminal and starts it there, as the designer, with no
    privilege. It makes a TLS certificate and a 128-bit token, and writes
    both, with the port, to ~/.bifrost/tcp.hello (mode 600), which is read
    back exactly through the pixel channel: the token is never typed. Bifrost
    then connects to host:port (host defaults to the VNC host), accepts only
    that certificate, and logs in with the token; the server deletes the file
    at that moment. Commands, file reads and verified writes then go over it
    at network speed, with the same guards as every channel, and
    skill_relay('start') can carry SKILL over it. One client at a time;
    three failed logins, idle_minutes without a request, or eight hours end
    it, and its key, certificate and token go with it. stop ends it now.
    port 0 lets the server pick a free one; give one when only a known port
    is open between here and the server.
    """
    from . import assets
    from .tcprelay import TcpUnavailable
    link = SESSION.tcp
    home = SESSION.cfg.remote.home
    if action == "status":
        out = link.status()
        probe = SESSION.transports.get("tcp")
        out["transport"] = probe.as_dict() if probe else None
        out["benched"] = SESSION.transports.benched.get("tcp")
        return _dump(out)
    if action == "stop":
        was_started = bool(link.token)
        link.stop()
        # If the connection had already gone, end it on the server as well.
        killed = SESSION.shell.run(
            f"if [ -s {home}/tcp.pid ]; then kill $(cat {home}/tcp.pid) && echo stopped; "
            "else echo none; fi", confirm=True, timeout_s=30.0)
        SESSION.transports.replace(transport_mod.Probe(
            "tcp", False, frozenset(), rank=20, note="stopped"))
        return _dump({"running": False, "was_started": was_started,
                      "server": killed.stdout.strip()})
    if action != "start":
        return "[bad_input] action is start, stop or status"
    SESSION.guard.vet_confirm(confirm, "starting the TCP relay, a listening service on "
                                       "the design server")
    if link.reconnect():
        SESSION.transports.replace(link.probe())
        SESSION.transports.unbench("tcp")
        return _dump({"running": True, "reconnected": True, **link.status()})
    target = host or SESSION.cfg.connection.host
    if not 0 <= int(port) < 65536 or not 1 <= float(idle_minutes) <= 480:
        return "[bad_input] port is 0 to 65535 and idle_minutes 1 to 480"
    # 1. Can the server run it? Python 3.6 or later (secrets) and openssl.
    check = SESSION.shell.run(
        "command -v openssl >/dev/null && python3 -c 'import ssl, secrets; print(\"AGTCP-OK\")'",
        timeout_s=60.0)
    if "AGTCP-OK" not in check.stdout:
        return _dump({"running": False,
                      "note": "the design server needs python3 (3.6 or later) and openssl "
                              "for the TCP relay; every capability still works over the "
                              "VNC channel", "server_said": check.stdout[-400:]})
    # 2. The script, verified by readback like every write.
    upload = SESSION.put_remote(assets.read_asset("ag_tcp.py").encode("utf-8"),
                                f"{home}/ag_tcp.py")
    # 3. Start it, detached from the terminal; nothing secret on its command line.
    SESSION.shell.run(
        f"rm -f {home}/tcp.hello; nohup python3 {home}/ag_tcp.py --port {int(port)} "
        f"--dir {home} --idle {int(float(idle_minutes) * 60)} > {home}/tcp.log 2>&1 "
        "< /dev/null &", confirm=True, timeout_s=30.0)
    ready = SESSION.shell.run(
        f"for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do [ -s {home}/tcp.hello ] && "
        f"break; sleep 1; done; [ -s {home}/tcp.hello ] && echo AGTCP-READY || "
        f"tail -5 {home}/tcp.log", timeout_s=60.0)
    if "AGTCP-READY" not in ready.stdout:
        return _dump({"running": False, "note": "the relay did not start",
                      "server_said": ready.stdout[-600:]})
    # 4. Port, fingerprint and token, read exactly, never typed.
    hello = SESSION.read_remote(f"{home}/tcp.hello", max_bytes=400).text.split()
    if len(hello) != 4 or hello[0] != "AGTCP":
        return _dump({"running": False, "note": "the relay's hello file was not as written"})
    _, got_port, fingerprint, token = hello
    try:
        link.connect(target, int(got_port), fingerprint, token)
    except (TcpUnavailable, OSError) as exc:
        SESSION.shell.run(f"[ -s {home}/tcp.pid ] && kill $(cat {home}/tcp.pid)",
                          confirm=True, timeout_s=30.0)
        return _dump({"running": False, "stopped_on_server": True,
                      "note": f"the relay started on the server, port {got_port}, but this "
                              f"machine could not use it at {target}: {exc}. The network "
                              "between here and there is closed to that port (try one "
                              "that is open with port=, or another host=); the relay "
                              "has been stopped."})
    started = time.monotonic()
    ping = link.call({"op": "ping"}, timeout_s=10.0)
    ping_s = round(time.monotonic() - started, 4)
    SESSION.transports.replace(link.probe())
    SESSION.transports.unbench("tcp")
    SESSION.journal.record("tcp_relay_started", host=target, port=int(got_port),
                           certificate_sha256=fingerprint, ping_s=ping_s)
    return _dump({"running": True, **link.status(), "ping_s": ping_s,
                  "server_pid": ping.get("pid"),
                  "upload_verified": bool(upload.get("verified", True)),
                  "serving": SESSION.transports.report()["serving"],
                  "note": "commands, reads and writes now go over the TCP relay where it "
                          "is the fastest channel; skill_relay('start', confirm=true) "
                          "carries SKILL over it too. tcp_relay('stop') ends it."})


@mcp.tool()
@guarded
def probe_transports() -> str:
    """Measure what this site actually allows, and use what works.

    Tries SSH if a host is configured, and tests whether the VNC server
    forwards clipboard cut text by copying a nonce on the far side and seeing
    whether it arrives intact. Both are measured rather than assumed: a site
    can disable paste into a session and leave copy out of it alone, and the
    only way to know is to try.

    Worth running once after connecting, and again if reads become slow --
    a policy can change under a running session.
    """
    return _dump(SESSION.probe_transports())


@mcp.tool()
@guarded
def configure_ssh(host: str, user: str = "", port: int = 22,
                  key_file: str = "", known_hosts: str = "",
                  trust_on_first_use: bool = False) -> str:
    """Point the fast transport at a machine, then probe it.

    Key files and the SSH agent are the way in. **No password is accepted
    here and none is stored**, so nothing secret reaches the config file or
    the audit record.

    Unknown hosts are refused unless `trust_on_first_use` is set, and a host
    whose key has *changed* is refused either way -- that is the case worth
    refusing, because an agent that accepts whatever key it is offered can be
    handed a different machine, and this account can reach design data.

    Nothing is required: the VNC channel works with none of this opened.
    """
    s = SESSION.cfg.ssh
    s.host, s.user, s.port = host, user, int(port)
    s.key_file, s.known_hosts = key_file, known_hosts
    s.trust_on_first_use = bool(trust_on_first_use)
    SESSION.cfg.save()
    SESSION.transports.unbench("ssh")
    return _dump({
        "configured": {"host": host, "user": user, "port": int(port),
                       "key_file": key_file or "agent or default identities",
                       "trust_on_first_use": bool(trust_on_first_use)},
        "probe": SESSION.probe_transports(),
    })


@mcp.tool()
@guarded
def pin_transport(capability: str, transport: str | None = None) -> str:
    """Force one capability onto one channel, or release it back to automatic.

    capability is "exec", "read" or "write". Pass no transport to unpin.

    A pin that cannot be honoured raises rather than quietly falling back,
    because somebody chose it deliberately and a silent downgrade would hide
    that their choice is not in effect.
    """
    try:
        SESSION.transports.pin(capability, transport)
    except (ValueError, transport_mod.TransportError) as exc:
        return _dump({"pinned": False, "reason": str(exc)})
    return _dump({"pinned": True, "report": SESSION.transports.report()})


@mcp.tool()
def license_status(feature: str | None = None, runs: int = 1,
                   command: str | None = None) -> str:
    """How many simulator licences are free, and who is holding the rest.

    Check this **before** launching anything that takes several at once --
    corners, Monte Carlo, an optimiser sweep. Simulator tokens are shared and
    finite, and an agent that starts twenty-seven corner runs without looking
    can take a team's afternoon.

    With a feature name it answers the only question that matters at that
    moment: can `runs` simultaneous runs start right now, or would they queue?
    A queued simulator produces no output and no error, which is
    indistinguishable from a hung run -- so knowing beforehand is worth more
    than diagnosing it afterwards.

    The lmstat command differs between sites; pass `command` if the default
    is not right, and ask the CAD team rather than guessing a licence path.
    Nothing here checks out or releases anything.
    """
    cmd = command or "lmstat -a"
    probe = SESSION.shell.run(cmd, timeout_s=90.0)
    if probe.exit_code != 0 and not probe.stdout.strip():
        return _dump({
            "available": False,
            "command": cmd,
            "note": (
                "lmstat did not run"
                + (f": {probe.stdout.strip()[:200]}" if probe.stdout.strip() else "")
                + ". It usually lives in the Cadence or Flexera install and "
                  "may need LM_LICENSE_FILE set. Ask the CAD team for the "
                  "command they use."
            ),
        })

    features = licenses_mod.parse_lmstat(probe.stdout)
    payload = {
        "available": True,
        "command": cmd,
        "summary": licenses_mod.summarise(features),
        "features": [f.as_dict() for f in features],
    }
    if feature:
        payload["request"] = licenses_mod.advise(features, feature, runs)
    return _dump(payload)


@mcp.tool()
def list_dialogs() -> str:
    """What dialogs are open on the remote desktop, with exact geometry.

    Call this the moment a SKILL call times out, and before a long run. A
    modal Virtuoso form blocks the CIW completely, and over VNC that is
    indistinguishable from a slow machine -- the agent keeps typing into a
    window that is not listening.

    This asks X what windows exist rather than reading the screen, so the
    titles and coordinates are facts. It works while the CIW is frozen,
    because a Virtuoso form is application-modal and the xterm behind the
    shell is a different application.

    Nothing is dismissed. Dialogs whose title mentions saving, replacing or
    discarding are marked `destructive`: both answers change what happens to
    the designer's work, so show it to them rather than answering it.
    """
    return _dump(SESSION.find_dialogs())


@mcp.tool()
@guarded
def close_dialog(window_id: str, confirm: bool = False) -> str:
    """Ask one dialog to close, the way its own title-bar button would.

    This sends the window manager's close request. For an ordinary form that
    is the same as pressing Cancel: it abandons the dialog and commits
    nothing. It does not choose between a dialog's buttons and does not
    pretend to -- there is no safe way to guess which button means what.

    Refused outright when the dialog's title mentions saving, replacing or
    discarding. "Save changes before closing?" has no safe automatic answer:
    cancelling discards the work as surely as answering No does. Show the
    designer `list_dialogs` output and let them decide.

    For anything else, list_dialogs gives exact geometry, so a deliberate
    vnc_click lands on the button it was aimed at rather than where a
    screenshot suggested.
    """
    found = SESSION.find_dialogs()
    if not found.get("available"):
        return _dump({"closed": False, "reason": found.get("note")})

    wanted = window_id.strip().lower()
    match = next(
        (d for d in found["dialogs"] if d["id"].lower() == wanted
         or d["title"].strip().lower() == wanted),
        None,
    )
    if match is None:
        return _dump({
            "closed": False,
            "reason": f"no open dialog with id or title {window_id!r}",
            "open": [d["id"] + " " + d["title"] for d in found["dialogs"]],
        })

    allowed, why = dialogs_mod.button_safety(
        "close", destructive=bool(match["destructive"]))
    if not allowed:
        return _dump({
            "closed": False, "dialog": match, "reason": why,
            "next": "show the designer this dialog and ask what it should be",
        })

    SESSION.guard.vet_confirm(confirm, f"closing the dialog {match['title']!r}")
    result = SESSION.shell.run(f"wmctrl -i -c {match['id']}",
                               confirm=True, timeout_s=45.0)
    if result.exit_code != 0:
        return _dump({
            "closed": False, "dialog": match,
            "reason": (
                "wmctrl could not close it"
                + (f": {result.stdout.strip()[:200]}" if result.stdout.strip() else "")
                + ". If wmctrl is not installed, use the geometry above with "
                  "vnc_click, after showing the designer what the dialog says."
            ),
        })
    after = SESSION.find_dialogs()
    still = any(d["id"].lower() == match["id"].lower()
                for d in after.get("dialogs", []))
    return _dump({
        "closed": not still,
        "dialog": match,
        "verified": not still,
        "remaining": after.get("summary"),
        "note": ("the window list was read again afterwards, so this says what "
                 "happened rather than what was asked for"),
    })


@mcp.tool()
@guarded
def declare_pdk(roots: list[str], why: str = "") -> str:
    """Declare where the PDK lives, so this tool refuses to read inside it.

    One rule follows from this and only one: the **contents** of a file under
    one of these roots are never returned to the session. Everything else is
    unchanged. Attach a model file or a rule deck to any tool that needs it
    and use what that run produces -- a gm/ID table, an operating point, a DRC
    report -- with no restriction. Those come from the simulation, not from
    the PDK, and they are ordinary results.

    Give the directories the foundry kit is installed in. The designer is the
    only one who knows; never guess, and never write a PDK path into the
    repository. Declaring is cumulative and cannot be undone in a session.

    This stops an agent from reading inside the PDK -- by accident, through a
    confused instruction, or because a plausible path turned up in a log. It
    is not a replacement for filesystem permissions and must not be described
    as one to a foundry.
    """
    added = SESSION.guard.pdk.declare(*roots, why=why)
    SESSION.cfg.save()
    return _dump({
        "declared": added,
        "roots": list(SESSION.guard.pdk.roots),
        "effect": "contents under these roots are never read back; paths may "
                  "still be attached to simulators, and what those runs "
                  "produce carries no restriction",
    })


@mcp.tool()
def pdk_report() -> str:
    """What the PDK boundary did: paths passed along, and reads refused.

    Show this in a design review or to a foundry. `referenced_not_read` is
    every PDK path this session handed to a simulator without opening;
    `refused` is every attempt to read inside the box that was stopped.
    """
    return _dump(SESSION.guard.pdk.report())


@mcp.tool()
@guarded
def set_dry_run(enabled: bool) -> str:
    """Make every write report what it would do instead of doing it."""
    SESSION.cfg.safety.dry_run = bool(enabled)
    SESSION.cfg.save()
    note = "dry run set locally"
    try:
        SESSION.ciw.run(f"ag_setDryRun({'t' if enabled else 'nil'})")
        note = "dry run set locally and in Virtuoso"
    except VVError as exc:
        note = f"set locally; Virtuoso not updated ({exc})"
    return _dump({"dry_run": SESSION.cfg.safety.dry_run, "note": note})


@mcp.tool()
@guarded
def journal_tail(lines: int = 40) -> str:
    """The last entries of this session's local journal: every command typed,
    every file uploaded and every result read, with timestamps."""
    return "\n".join(SESSION.journal.tail(lines)) or "journal is empty"


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("VIRTUOSO_VNC_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("bifrost-mcp %s starting", __version__)
    mcp.run()


if __name__ == "__main__":
    main()


# ------------------------------------------------- circuit understanding
@mcp.tool()
@guarded
def analyse_circuit(lib: str, cell: str, view: str = "schematic",
                    fresh: bool = False) -> str:
    """Read a schematic and return it as a circuit, not a device list.

    Identifies differential pairs, current mirrors (with their ratios),
    cascodes, bias nets, supplies and output devices, so you can reason about
    the topology instead of re-deriving it from the netlist every time.
    Costs one read, often none: the read goes through the schematic mirror as
    get_schematic's does (fresh=true checks with Virtuoso first). All the
    analysis happens locally.
    """
    circuit, result = SESSION.read_circuit(lib, cell, view, fresh=fresh)
    payload = circuit.summary()
    payload["read_via"] = result.source
    payload["exact"] = result.exact
    if getattr(result, "mirror", None) is not None:
        payload["mirror"] = result.mirror
    return _dump(payload)


def _record_tier(block: str | None, tier: str, check: str, status: str,
                 evidence: str, detail: str = "") -> dict | None:
    """Put a tool's own result in the verification ledger, if a block is named."""
    if not block:
        return None
    result = ledger.record(SESSION.journal, ledger.make_result(
        block, tier, check, status, evidence=evidence, detail=detail))
    return {"block": result.block, "tier": tier, "check": check,
            "status": status, "see": "verification_status"}


def _findings_status(counts: dict) -> str:
    """Findings are not verdicts: any high or medium one is the designer's call."""
    return "open" if counts.get("high") or counts.get("medium") else "pass"


@mcp.tool()
@guarded
def review_schematic(lib: str, cell: str, view: str = "schematic",
                     min_length: float | None = None,
                     block: str | None = None, fresh: bool = False) -> str:
    """Review a schematic for the mistakes that cost silicon.

    Checks matching on differential pairs, how current-mirror ratios are
    built, minimum-length devices in analog roles, floating gates, open
    terminals, bulk ties and asymmetric loading. Findings are ranked and each
    says why it matters -- none of them is a verdict, since a deliberate
    asymmetry is a normal thing to find.

    Pass min_length (in metres, e.g. 1.5e-07) to use the real process minimum
    rather than inferring it from the design. Name the block (its lib/cell)
    to record the result as its "checks" tier; high or medium findings leave
    it open until fixed, or accepted by the designer with record_tier. The
    read goes through the schematic mirror as get_schematic's does;
    fresh=true checks with Virtuoso first.
    """
    circuit, result = SESSION.read_circuit(lib, cell, view, fresh=fresh)
    options = ReviewOptions(min_length=min_length) if min_length else ReviewOptions()
    payload = summarise(run_review(circuit, options))
    payload["cell"] = f"{lib}/{cell}/{view}"
    payload["description"] = circuit.summary()["description"]
    payload["exact"] = result.exact
    if getattr(result, "mirror", None) is not None:
        payload["mirror"] = result.mirror
    if not result.exact:
        payload["warning"] = (
            "this review is based on an OCR read, so the numbers in it are not "
            "guaranteed. Calibrate the pixel channel before acting on it."
        )
    recorded = _record_tier(
        block, "checks", "review",
        _findings_status(payload["counts"]) if result.exact else "incomplete",
        f"{lib}/{cell}/{view}", payload["headline"])
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


# ------------------------------------------------------ transactional edits
@mcp.tool()
@guarded
def tx_begin(name: str, lib: str, cell: str, view: str = "schematic") -> str:
    """Open an all-or-nothing edit on a cell, snapshotting it first.

    Changes staged against this transaction land together or not at all: if
    any one of them fails its readback, every change already applied is put
    back. That is what stops a dropped link leaving one half of a differential
    pair resized. The snapshot is read through the schematic mirror, checked
    against Virtuoso first.
    """
    return _dump(SESSION.transaction(name, lib, cell, view).begin())


@mcp.tool()
@guarded
def tx_stage(name: str, instance: str, param: str, value: str) -> str:
    """Queue one parameter change on an open transaction. Writes nothing.

    Staging the same instance and parameter again replaces the earlier value.
    """
    return _dump(SESSION.transactions.get(name).stage(instance, param, value))


@mcp.tool()
@guarded
def tx_diff(name: str) -> str:
    """The before/after table for a transaction, for a human to read.

    It warns (unmatched) when the plan would leave a differential pair
    mismatched that matches now.
    """
    return _dump(SESSION.transactions.get(name).diff())


@mcp.tool()
@guarded
def tx_commit(name: str, confirm: bool = False, allow_unmatched: bool = False) -> str:
    """Apply every staged change, verifying each, or roll them all back.

    Show the designer tx_diff first. With agent.il 1.5.0 the whole plan goes
    in one call (how=one_trip): Virtuoso refuses it, writing nothing, if a
    value changed since tx_begin (stale) or the cell has unsaved edits; else
    it sets every value, reads every one back and saves once, or puts every
    value back. Otherwise a call per change (how=per_change).

    A plan that would leave a differential pair mismatched, where it matches
    now, is refused unless allow_unmatched=true (an offset trim, say). If the
    result says clean=false, stop and tell the designer: the cell is in a
    mixed state that needs a person.
    """
    return _dump(SESSION.transactions.get(name).commit(
        confirm=confirm, allow_unmatched=allow_unmatched))


@mcp.tool()
@guarded
def tx_revert(name: str, confirm: bool = False) -> str:
    """Undo a committed transaction, putting every value back.

    In one call where the commit went in one: refused, writing nothing, if a
    value changed since the commit, so someone else's edit is not undone.
    """
    return _dump(SESSION.transactions.get(name).revert(confirm=confirm))


@mcp.tool()
@guarded
def tx_list() -> str:
    """Every transaction in this session and what state it is in."""
    return _dump(SESSION.transactions.list())


# ------------------------------------------------------------- simulation
@mcp.tool()
@guarded
def psf_summary(path: str) -> str:
    """Read a PSF ASCII result file and report its sweep and trace names.

    Look at this before measuring anything: it tells you what the traces are
    actually called, which varies with how the testbench was built.
    """
    read = SESSION.read_remote(path)
    data = parse_psf_ascii(read.text)
    payload = data.summary()
    payload["bytes"] = len(read.data)
    payload["read_via"] = read.transport
    return _dump(payload)


@mcp.tool()
@guarded
def measure_ac(path: str, trace: str, label: str | None = None,
               spec: dict | None = None) -> str:
    """Measure gain, bandwidth and stability margins from an AC result.

    Give a label to keep the result so compare_measurements can use it later.
    Give a spec as {"metric": {"min": x, "max": y}} to get a pass/fail against
    it. Metrics are dc_gain_db, ugbw_hz, phase_margin_deg, gain_margin_db and
    bandwidth_3db_hz.
    """
    read = SESSION.read_remote(path)
    data = parse_psf_ascii(read.text)
    measured = measure_ac_trace(data, trace)
    payload = {"path": path, "trace": trace, "points": data.points,
               "measurements": measured.as_dict()}
    if label:
        SESSION.measurements[label] = measured.as_dict()
        payload["stored_as"] = label
    if spec:
        payload["spec"] = check_spec(measured.as_dict(), spec)
    return _dump(payload)


@mcp.tool()
@guarded
def compare_measurements(before: str, after: str, spec: dict | None = None) -> str:
    """Did the change help? Compare two stored measurement sets, metric by metric.

    This is what makes a design loop closed: schCheck says a schematic is
    wired up, and this says whether the circuit still does its job.
    """
    known = ", ".join(sorted(SESSION.measurements)) or "none"
    for label in (before, after):
        if label not in SESSION.measurements:
            return f"[not_found] no measurements stored as {label!r}; have: {known}"
    return _dump(compare_runs(SESSION.measurements[before],
                              SESSION.measurements[after], spec))


# ---------------------------------------------------------- the remote shell
@mcp.tool()
@guarded
def shell_run(command: str, confirm: bool = False, timeout_s: float = 120.0,
              workdir: str | None = None, max_bytes: int = 60000) -> str:
    """Run a shell command on the EDA box and get its output back exactly.

    stdout, stderr and the exit status all come back byte-exact through the
    pixel channel -- this is not an OCR read. Use it for everything that is a
    command rather than a SKILL call: SOS check-in and check-out, GDS
    streaming, reading simulation logs, running existing scripts, inspecting
    files.

    Commands that plainly only read (ls, cat, grep, find, md5sum and friends,
    with no redirection or chaining) run straight away. Anything else needs
    confirm=true, and you should say what it will change first. A short list
    of commands is refused outright.

    For something slow or very chatty, use shell_capture instead.
    """
    return _dump(SESSION.run_command(command, confirm=confirm,
                                   timeout_s=timeout_s, workdir=workdir,
                                   max_bytes=max_bytes).as_dict())


@mcp.tool()
@guarded
def shell_capture(command: str, remote_path: str, confirm: bool = False) -> str:
    """Start a long command in the background, writing its output to a file.

    The right shape for a stream-out, a regression run, or anything that
    produces more than a screenful. Returns at once; the file ends with an
    AGRC= line when the command has finished. Read it with read_remote_file.
    """
    return _dump(SESSION.shell.capture(command, remote_path,
                                       confirm=confirm).as_dict())


# ------------------------------------------------- hierarchy, layout, symbol
@mcp.tool()
@guarded
def get_hierarchy(lib: str, cell: str, view: str = "schematic",
                  max_depth: int = 6, max_nodes: int = 400) -> str:
    """Walk a design hierarchy and return it as an indented tree.

    Both depth and node count are capped, because a full custom hierarchy can
    run to tens of thousands of instances and the only way out of this machine
    is a screenshot. If a cap is hit the reply says so rather than quietly
    truncating. Cells from basic and analogLib are left out.
    """
    return _result(SESSION.skill.get_hierarchy(lib, cell, view, max_depth,
                                               max_nodes))


@mcp.tool()
@guarded
def get_layout(lib: str, cell: str, view: str = "layout") -> str:
    """Layout instances, the cell boundary, and a shape count per layer.

    Every shape individually would be far too much to read back over this
    channel. For real geometry, stream GDS out with shell_capture and work on
    the file.
    """
    return _result(SESSION.skill.get_layout(lib, cell, view))


@mcp.tool()
@guarded
def get_symbol(lib: str, cell: str, view: str = "symbol") -> str:
    """A symbol's pins and their directions: what a parent sees of this cell."""
    return _result(SESSION.skill.get_symbol(lib, cell, view))


@mcp.tool()
@guarded
def get_cell_properties(lib: str, cell: str, view: str = "schematic") -> str:
    """Every property on a cellview, where site and PDK metadata tends to live."""
    return _result(SESSION.skill.get_properties(lib, cell, view))


@mcp.tool()
@guarded
def virtuoso_version() -> str:
    """Which Virtuoso this is, and which agent.il is loaded.

    Worth recording early: several SKILL calls have changed signature between
    releases, and knowing the version turns a mystery into a known issue. Also
    says whether this release has a compatibility record (skill_selftest).
    """
    result = SESSION.skill.version_info()
    release = selftest.release_from(result.lines)
    if release:
        SESSION.ciw.release, SESSION.ciw._looked = release, True
        SESSION.ciw.gate = selftest.gate_for(SESSION.cfg.compat, release)
    return _result(result, note=_release_note(release))


# -------------------------------------------------------- machine profiles
@mcp.tool()
@guarded
def profile_save(name: str) -> str:
    """Save the current machine's calibration under a name.

    Calibration is specific to one desktop and one window layout, so somebody
    with two design servers needs two of everything. Save one per machine and
    switch with profile_use.
    """
    out = SESSION.cfg.save_profile(name)
    SESSION.cfg.save()
    return _dump(out)


@mcp.tool()
@guarded
def profile_use(name: str) -> str:
    """Switch to a saved machine profile. Reconnect afterwards."""
    out = SESSION.cfg.use_profile(name)
    SESSION.cfg.save()
    SESSION.terminal.state.prepared = False
    SESSION.bootstrapped = False
    return _dump(out)


@mcp.tool()
@guarded
def profile_list() -> str:
    """Every saved machine profile, and which one is active."""
    return _dump(SESSION.cfg.list_profiles())


@mcp.tool()
@guarded
def profile_delete(name: str, confirm: bool = False) -> str:
    """Forget a saved machine profile."""
    SESSION.guard.vet_confirm(confirm, f"deleting profile {name!r}")
    out = SESSION.cfg.delete_profile(name)
    SESSION.cfg.save()
    return _dump(out)


# ------------------------------------- design-down / verify-up: the flow
@mcp.tool()
@guarded
def topology_options(spec: dict, vdd: float, clocked: bool = False,
                     assumptions: dict | None = None, count: int = 3) -> str:
    """Two or three ranked topologies for a block spec, each with its reasons (H3).

    spec uses the check_spec form, {"dc_gain_db": {"min": 60}, ...}, and reads
    dc_gain_db, output_swing_v, input_cm_v ({"min": lo, "max": hi} in volts),
    ugbw_hz, input_noise_v_rthz, offset_v and power_w. vdd is the supply in
    volts; clocked says whether the block is sampled (it decides auto-zero
    versus chopper for a tight offset). assumptions overrides the generic
    first-order values: {"intrinsic_gain": gm/gds, "vov": V, "vth": V}.

    Every structure that cannot meet a hard limit is listed under rejected,
    with the reason. The topology is the designer's decision: show them the
    candidates, then record what they pick with choose_topology. Needs no
    connection; nothing is read or written.
    """
    return _dump(rank_topologies(dict(spec), float(vdd), clocked=clocked,
                                 assumptions=assumptions, count=count))


@mcp.tool()
@guarded
def choose_topology(block: str, topology: str, reason: str,
                    alternatives: list[str] | None = None) -> str:
    """Record the designer's topology choice for a block, with their reason.

    topology may be one of the candidates from topology_options or one the
    designer adds. The choice and its reason go into the session record, so
    audit_report shows each decision with why it was made (H1). Record only
    what the designer decided; do not choose for them.
    """
    if not reason.strip():
        return "[bad_input] give the designer's reason; a choice without one cannot be audited"
    entry = {"block": block, "topology": topology, "reason": reason.strip(),
             "alternatives": list(alternatives or [])}
    SESSION.topology_choices[block] = entry
    SESSION.journal.record("design_decision", step="topology",
                           what=f"{block}: {topology}", reason=entry["reason"],
                           evidence=("chosen over " + ", ".join(entry["alternatives"])
                                     if entry["alternatives"] else ""))
    return _dump({"recorded": entry,
                  "next": "size it with propose_sizing, then verify upward"})


@mcp.tool()
@guarded
def propose_sizing(lib: str, cell: str, goal: str, view: str = "schematic",
                   factor: float = 2.0) -> str:
    """Concrete device changes for a stated goal, with the trade-off named.

    goal is one of: gain, bandwidth, noise, matching, headroom, power, fix.
    "fix" turns the review's findings into changes. Every proposal's changes
    go straight into a transaction, so this is a plan you can execute, not
    advice.

    These are first-order scalings and they are sublinear at short channel
    lengths. Show the designer the trade-off, apply in a transaction, and
    simulate.
    """
    circuit, _ = SESSION.read_circuit(lib, cell, view)
    findings = run_review(circuit) if goal == "fix" else None
    proposals = make_proposals(circuit, goal, factor=factor, findings=findings)
    return _dump(summarise_proposals(proposals, goal))


@mcp.tool()
@guarded
def plan_sweep(lib: str, cell: str, instances: list[str], parameter: str,
               multipliers: list[float], view: str = "schematic") -> str:
    """Build a set of candidate sizings by scaling one parameter.

    Changing one thing, simulating, and changing it again is a slow bisection
    done by hand. Generate the candidates, run them, and compare the set --
    which is also the only honest way to show a trade-off.
    """
    circuit, _ = SESSION.read_circuit(lib, cell, view)
    plan = build_sweep(circuit, instances, parameter, multipliers)
    return _dump({
        "parameter": parameter, "instances": instances,
        "candidates": [c.as_dict() for c in plan],
        "next": "apply each in its own transaction, simulate, then pareto_rank "
                "the measured results",
    })


@mcp.tool()
@guarded
def pareto_rank(candidates: list[dict], objectives: dict) -> str:
    """Which candidates are real choices, given what you are optimising.

    candidates: [{"label": "lx2", "metrics": {"dc_gain_db": 54, ...}}, ...]
    objectives: {"dc_gain_db": "max", "ugbw_hz": "max", "area_um2": "min"}

    Returns the non-dominated set. Show the designer the front; do not pick
    from it yourself.
    """
    parsed = [
        SizingCandidate(label=str(c.get("label", f"candidate {i}")),
                        changes=[], metrics=dict(c.get("metrics") or {}))
        for i, c in enumerate(candidates)
    ]
    return _dump(rank_pareto(parsed, dict(objectives)))


@mcp.tool()
@guarded
def check_operating_point(path: str, lib: str | None = None,
                          cell: str | None = None, view: str = "schematic",
                          plan: dict | None = None,
                          block: str | None = None) -> str:
    """Are the devices where the sizing said they would be?

    Reads the table written by examples/ocean/oppoint.ocn and checks every
    device's region, its gm/ID against the role it plays, and whether it has
    any headroom left. Give lib/cell so roles can be worked out from the
    topology, and a plan like {"M1": {"gm_id": 16}} to check against what the
    sizing actually intended.

    Run this before reading any AC result. A pair in triode makes every
    number above it fiction. Name the block to record the result as its
    "operating_point" tier.
    """
    read = SESSION.read_remote(path)
    points = parse_op_table(read.text)
    circuit = None
    if lib and cell:
        circuit, _ = SESSION.read_circuit(lib, cell, view)
    findings = opcheck_devices(points, circuit, plan)
    if circuit is not None:
        findings = findings + check_h4_rules(circuit, points)
    payload = opcheck_summary(points, findings)
    payload["source"] = path
    recorded = _record_tier(
        block, "operating_point", "operating_point",
        _findings_status(payload["counts"]) if points else "incomplete",
        path, payload["headline"])
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


@mcp.tool()
@guarded
def check_sim_log(path: str) -> str:
    """Alive, converged, settled? Ask before reading any result.

    A number taken from a run that did not converge is worse than no number:
    it is plausible, and it will be defended in a review.
    """
    read = SESSION.read_remote(path)
    return _dump(check_run_log(read.text).as_dict())


# ------------------------------------------------------- testbenches (H2)
@mcp.tool()
@guarded
def plan_testbench(dut_lib: str, dut_cell: str, roles: dict, tier: str = "ideal",
                   bench_cell: str | None = None, bench_lib: str = "agent_scratch",
                   real: list[dict] | None = None,
                   pins: list[str] | None = None) -> str:
    """Plan a testbench for a block (H2). Writes nothing; show the plan first.

    Tier "ideal" drives the block from ideal analogLib sources, so a failure is
    the block's own. Tier "real" adds the chip's real cells (load, bias,
    clock) listed in real: [{"name": "XLOAD", "lib": ..., "cell": ...,
    "connect": {terminal: net}}]. Verify against ideal sources first.

    roles maps EVERY pin on the DUT's symbol to one role, with values from the
    spec -- nothing is assumed:
      {"supply": 0.9}  {"ground": true}  {"bias_voltage": 0.45}
      {"bias_current": 20e-6, "into_dut": true}
      {"input": {"dc": 0.45, "ac": 0.5}}   (ac -0.5 for the other half)
      {"input": {"dc": 0.45, "sine": {"amplitude": 0.1, "frequency": 1e6}}}
      {"clock": {"low": 0, "high": 0.9, "period": 1e-9, "rise": 20e-12}}
      {"output": true, "load_cap": 1e-12}
    Any role may add "net": "name". The pins are read from the symbol unless
    given. Next: show the designer the plan, then build_testbench.
    """
    if pins is None:
        result = SESSION.ciw.read_all_pages(SESSION.skill.get_symbol(dut_lib, dut_cell))
        if not result.ok:
            return f"[not_found] could not read the symbol of {dut_lib}/{dut_cell}:\n{result.text}"
        pins = symbol_pins(result.lines)
    try:
        bench = plan_bench(dut_lib=dut_lib, dut_cell=dut_cell, pins=list(pins),
                           roles=dict(roles), tier=tier, bench_lib=bench_lib,
                           bench_cell=bench_cell, real=real)
    except BenchError as exc:
        return f"[bad_input] {exc}"
    SESSION.benches[bench.cell] = bench
    payload = bench.review()
    if tier == "real" and not any(
            b.tier == "ideal" and b.dut.cell == dut_cell for b in SESSION.benches.values()):
        payload["notes"].append("no ideal-tier bench for this block in this session; "
                                "verify it against ideal sources first")
    payload["next"] = (f"show this to the designer, then build_testbench("
                       f"{bench.cell!r}, confirm=true)")
    return _dump(payload)


@mcp.tool()
@guarded
def build_schematic(manifest: dict, confirm: bool = False) -> str:
    """Create a new schematic from a manifest, then check it against the manifest.

    manifest: {"lib", "cell", "instances": [{"name", "lib", "cell", "view"
    (default "symbol"), "x", "y", "orient", "params": {...}}], "nets":
    {"net": ["INST.TERM", ...]}, "pins": [{"net", "direction" (input, output
    or inputOutput), "x", "y"}], "symbol": true to generate the symbol too}.
    Coordinates are optional: given, they are used exactly; missing, the
    instances go in a row and the pins in a column. Every terminal is
    connected by a short wire and a net label, so nets join by name.

    Only into a write-allowlisted library; an existing schematic or symbol is
    never overwritten. The manifest is checked before anything is sent; then
    it is typed onto the box as data (never evaluated), agent.il builds it,
    and the schematic is read back and compared terminal by terminal. Show
    the designer the manifest first; needs confirm=true.
    """
    try:
        plan = manifest_mod.parse(manifest)
    except manifest_mod.ManifestError as exc:
        return f"[bad_input] {exc}"
    SESSION.guard.vet_write_lib(plan.lib)
    SESSION.guard.vet_confirm(confirm, f"creating {plan.lib}/{plan.cell}")
    return _dump(_build_plan(plan))


def _manifest_of(lib: str, cell: str, new_lib: str, new_cell: str,
                 view: str = "schematic") -> tuple[dict, Any]:
    """The manifest that rebuilds lib/cell as new_lib/new_cell, and the circuit read."""
    circuit, _ = SESSION.read_circuit(lib, cell, view)
    instances, nets = [], {}
    for name, device in circuit.devices.items():
        dev_lib, _, dev_cell = device.master.partition("/")
        instances.append({"name": name, "lib": dev_lib, "cell": dev_cell,
                          "params": {k: v.strip('"') for k, v in device.params.items()}})
        for term, net in device.conns.items():
            nets.setdefault(net, []).append(f"{name}.{term}")
    pins = [{"net": net, "direction": direction}
            for net, direction in circuit.pins.items()]
    return ({"lib": new_lib, "cell": new_cell, "instances": instances, "nets": nets,
             "pins": pins, "symbol": bool(pins)}, circuit)


def _build_plan(plan) -> dict:
    """Type a checked manifest onto the box, build it, read it back, compare."""
    path = f"{SESSION.cfg.remote.home}/cells/{plan.cell}.txt"
    upload = SESSION.put_remote(plan.file_text().encode("ascii"), path)
    built = SESSION.ciw.read_all_pages(SESSION.skill.make_cell(path, plan.lib, confirm=True))
    payload = {"cell": f"{plan.lib}/{plan.cell}", "plan": plan.summary(),
               "upload_verified": bool(upload.get("verified", True)),
               "build": built.lines, "status": built.status}
    if built.status == "DRYRUN":
        payload["note"] = "dry run: nothing was built"
        return payload
    if built.status not in ("OK", "ERR"):
        payload["note"] = "the build did not run; nothing to check"
        return payload
    circuit, _ = SESSION.read_circuit(plan.lib, plan.cell)
    check = manifest_mod.verify(plan, circuit)
    payload["verification"] = check
    SESSION.journal.record(
        "design_decision", step="schematic",
        what=f"built {plan.lib}/{plan.cell} from a manifest "
             f"({len(plan.instances)} instances, {len(plan.pins)} pins)",
        reason="manifest reviewed by the designer",
        evidence=f"{check['connections_checked']} connections read back",
        outcome="verified" if check["verified"] else "mismatch")
    payload["next"] = ("open it for the designer to review, then review_schematic"
                       if check["verified"] else
                       "stop and show the designer the problems")
    return payload


@mcp.tool()
@guarded
def manifest_from_schematic(lib: str, cell: str, new_lib: str = "agent_scratch",
                            new_cell: str | None = None, view: str = "schematic") -> str:
    """A manifest that rebuilds an existing schematic: to copy, change, rebuild.

    Reads the schematic exactly and writes its instances (masters,
    parameters), every terminal's net and the pins as a manifest for
    build_schematic, aimed at new_lib/new_cell. Positions are not carried
    (the read gives connectivity, not geometry), so the rebuilt sheet is laid
    out in a row; connectivity is what is preserved. Change what you need,
    show the designer, then build_schematic.
    """
    manifest, circuit = _manifest_of(lib, cell, new_lib, new_cell or f"{cell}_copy", view)
    try:
        manifest_mod.parse(manifest)
        note = "ready for build_schematic once the designer has seen it"
    except manifest_mod.ManifestError as exc:
        note = f"edit before building: {exc}"
    return _dump({"from": f"{lib}/{cell}/{view}", "manifest": manifest, "note": note,
                  "skipped_basic": circuit.skipped_basic})


@mcp.tool()
@guarded
def build_testbench(bench_cell: str, confirm: bool = False) -> str:
    """Build a planned testbench in the scratch library, then verify it.

    Types the plan onto the box as a data file, has agent.il build the
    schematic from it (instances, parameters, and each terminal connected by a
    wire stub and a net label), then reads the bench back and compares every
    connection with the plan. An existing cellview is never overwritten.
    """
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        known = ", ".join(sorted(SESSION.benches)) or "none"
        return f"[not_found] no planned bench {bench_cell!r}; planned: {known}"
    SESSION.guard.vet_write_lib(bench.lib)
    SESSION.guard.vet_confirm(confirm, f"building testbench {bench.lib}/{bench.cell}")
    path = f"{SESSION.cfg.remote.home}/bench/{bench.cell}.txt"
    upload = SESSION.put_remote(bench.file_text().encode("ascii"), path)
    built = SESSION.ciw.read_all_pages(SESSION.skill.make_bench(path, bench.lib,
                                                                confirm=True))
    payload = {"bench": f"{bench.lib}/{bench.cell}", "tier": bench.tier,
               "upload_verified": bool(upload.get("verified", True)),
               "build": built.lines, "status": built.status}
    if built.status == "DRYRUN":
        payload["note"] = "dry run: nothing was built"
        return _dump(payload)
    if built.status not in ("OK", "ERR"):
        payload["note"] = "the build did not run; nothing to verify"
        return _dump(payload)
    circuit, _ = SESSION.read_circuit(bench.lib, bench.cell)
    check = verify_bench(bench, circuit)
    payload["verification"] = check
    SESSION.journal.record(
        "design_decision", step="testbench",
        what=f"built {bench.lib}/{bench.cell} ({bench.tier} tier) for "
             f"{bench.dut.lib}/{bench.dut.cell}",
        reason="planned with plan_testbench and reviewed",
        evidence=f"{check['connections_checked']} connections read back",
        outcome="verified" if check["verified"] else "mismatch")
    payload["next"] = ("open it in Virtuoso for the designer to review, then "
                       "testbench_script" if check["verified"] else
                       "stop and show the designer the problems")
    return _dump(payload)


def _bench_measures(bench, measures: list[dict], analyses: dict):
    """A bench's measure requests, the currents to save, and the supply map.

    power_w expands to one supply-current measure per supply; each is saved
    explicitly, since terminal currents are not saved by default, and the
    table header says which design variable is behind each, so power is
    worked out with that run's own supply voltage.
    """
    requests, saves = [], []
    wants_power = False
    for req in measures:
        if req.get("metric") == "power_w":
            wants_power = True
            for source in bench.supplies:
                requests.append({"metric": "supply_current_a", "source": source,
                                 "name": f"i_{source}"})
        else:
            requests.append(req)
    for req in requests:
        if req.get("metric") == "supply_current_a":
            saves.append(f"/{req.get('source')}/PLUS")
    built = build_measures(requests, analyses, ac_drive=bench.ac_drive or 1.0)
    supplies = ({f"i_{k}": bench.supply_vars[k] for k in bench.supplies}
                if wants_power else None)
    return built, saves, supplies


def _reference_pdk(paths, why: str, tool: str) -> None:
    """Record PDK paths handed to a simulator without being opened.

    The designer's model files and rule decks go *into* Spectre and Calibre,
    which read them where they belong. Nothing comes back here but results.
    Recording the hand-off is what lets an audit show which PDK files the tool
    passed along and that it never opened one itself.
    """
    for entry in paths or []:
        path = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        if isinstance(path, str) and path:
            SESSION.guard.pdk.reference(path, why=why, tool=tool)


def _put_script(script: str, path: str, table: str, built, **extra) -> str:
    upload = SESSION.put_remote(script.encode("ascii"), path)
    return _dump({"script": path, "results_table": table,
                  "measures": [m.as_dict() for m in built], **extra,
                  "upload_verified": bool(upload.get("verified", True))})


@mcp.tool()
@guarded
def testbench_script(bench_cell: str, analyses: dict, measures: list[dict],
                     label: str = "nominal", temp: float | None = None,
                     model_files: list[list[str]] | None = None) -> str:
    """Write the OCEAN for one run of a bench and put it on the box.

    analyses: {"dc": {"saveOppoint": true}, "ac": {"start": 1, "stop": 1e10,
    "dec": 20}, "tran": {"stop": 1e-6}} -- any OCEAN analysis and options.
    measures: built-ins {"metric": m, "net": "out"} (add "ref": "outn" for a
    differential output) where m is dc_gain_db, ugbw_hz, phase_margin_deg,
    gain_margin_db, bandwidth_3db_hz, final_value_v (a settled read: give
    "tolerance", default 1e-3) or supply_current_a ({"source": "VS_VDD"}); or
    {"metric": "power_w"} for every supply; or the designer's own
    {"name": n, "expr": "<OCEAN expression>"}. model_files: [[path, section]].
    Transient: slew_rate_v_per_s, settling_time_s (needs "percent"),
    overshoot_pct, each with "window": [t1, t2] (slew: "levels", default
    [10, 90]); thd_pct with "window" holding whole periods and "fundamental".
    Noise (needs a "noise" analysis with "p" and "n"): noise_out_vrms with
    "band": [f1, f2]; noise_in_v_per_rthz with "net" and "freq" (needs "ac").

    Gains are normalised by the bench's AC drive. The script writes a results
    table; run it with run_ocean, then check_sim_log, then read_sim_table.
    Use label "confirm" for the one confirming run after a choice is made.
    """
    _reference_pdk(model_files, "the simulator reads these models for the bench run", "testbench_script")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    table = f"{base}/{label}.txt"
    try:
        built, saves, supplies = _bench_measures(bench, measures, analyses)
        script = render_script(
            lib=bench.lib, cell=bench.cell, analyses=analyses, measures=built,
            runs=[Run(label, temp=temp,
                      model_files=[tuple(m) for m in (model_files or [])],
                      desvars=bench.supply_variables,
                      fixed=bench.fixed_variables)],
            results_dir=f"{base}/{label}", table_path=table, saves=saves,
            title=f"{bench.tier}-tier bench {bench.lib}/{bench.cell}, run {label}",
            supplies=supplies)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, built,
                       next=f"run_ocean({path!r}, confirm=true), poll check_sim_log, "
                            f"then read_sim_table({table!r})")


@mcp.tool()
@guarded
def rejection_script(bench_cell: str, ac: dict, net: str, ref: str | None = None,
                     freq: float | None = None, label: str = "rejection",
                     temp: float | None = None,
                     model_files: list[list[str]] | None = None) -> str:
    """Write the OCEAN that measures CMRR and PSRR of a bench, as one script.

    The bench's AC magnitudes are design variables, so the same bench runs
    differentially (as planned), in common mode (every AC input 1 V, 0 deg)
    and from each supply in turn (inputs off, that supply 1 V). ac: the AC
    analysis options, {"start": 1, "stop": 1e9, "dec": 20}. The gain of each
    run is read at freq (default: the start of the sweep, i.e. at DC). net and
    ref: the output, ref for a differential one. Then summarise_rejection.
    A single-ended bench (one AC input) gets PSRR but no CMRR.
    """
    _reference_pdk(model_files, "the simulator reads these models for the rejection runs", "rejection_script")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    table = f"{base}/{label}.txt"
    try:
        start = float((ac or {}).get("start", 0) or 0)
        at = float(freq) if freq is not None else start
        runs = rejection.rejection_runs(
            bench, label, temp=temp,
            model_files=[tuple(m) for m in (model_files or [])])
        measure = rejection.gain_measure(net, ref, at)
        script = render_script(
            lib=bench.lib, cell=bench.cell, analyses={"ac": dict(ac or {})},
            measures=[measure], runs=runs, results_dir=f"{base}/{label}",
            table_path=table,
            title=f"{bench.tier}-tier bench {bench.lib}/{bench.cell}, "
                  f"CMRR and PSRR at {fmt(at)} Hz")
    except OceanError as exc:
        return f"[bad_input] {exc}"
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, [measure],
                       runs={r.label: r.tags["mode"] for r in runs},
                       at_hz=at,
                       next=f"run_ocean({path!r}, confirm=true), poll check_sim_log, "
                            f"then summarise_rejection({table!r}, spec)")


@mcp.tool()
@guarded
def summarise_rejection(path: str, spec: dict | None = None,
                        block: str | None = None) -> str:
    """CMRR and PSRR from a rejection table, with the gain behind each.

    spec: {"cmrr_db": {"min": 60}, "psrr_db": {"min": 50}}; PSRR is judged on
    the worst supply. Name the block to record it in the ledger as the
    "rejection" check of its block_alone tier (block_in_context on a
    real-tier bench).
    """
    table = parse_table(SESSION.read_remote(path).text)
    try:
        payload = rejection.summarise(table, spec)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    payload.update(path=path, bench=table.bench)
    if spec and block:
        bench_tier = _bench_tier(table.bench)
        recorded = _record_tier(
            block, "block_in_context" if bench_tier == "real" else "block_alone",
            "rejection", "pass" if payload.get("pass") else
            ("fail" if payload.get("failed") else "incomplete"),
            path, f"bench_tier={bench_tier}; {payload['headline']}")
        payload["recorded"] = recorded
    return _dump(payload)


# -- physical verification ------------------------------------------------------
def _virtuoso_workdir() -> str | None:
    """Where Virtuoso was started, which is where its cds.lib usually is."""
    try:
        text = SESSION.ciw.run("getWorkingDir()").text.strip().strip('"')
    except VVError:
        return None
    return text if text.startswith("/") and physver.PATH_RE.match(text) else None


def _pv_run(kind: str, lib: str, cell: str, rules: str, workdir: str | None,
            label: str | None, confirm: bool, **options) -> str:
    SESSION.guard.vet_confirm(
        confirm, f"running {kind.upper()}: strmout"
        + (", si" if kind == "lvs" and not options.get("cdl") else "")
        + " and calibre on the EDA machine, writing only in the run directory")
    label = label or f"{lib}_{cell}_{kind}"
    if not re.match(r"^[A-Za-z0-9_.+-]+$", label):
        return "[bad_input] label must be one plain word"
    workdir = workdir or _virtuoso_workdir()
    if not workdir:
        return ("[bad_input] give workdir: the directory Virtuoso was started in, "
                "with the cds.lib it uses (getWorkingDir() did not say)")
    run_dir = f"{SESSION.cfg.remote.home}/pv/{label}"
    try:
        run = physver.plan_run(kind, lib=lib, cell=cell, rules=rules,
                               workdir=workdir, run_dir=run_dir, **options)
    except physver.PvError as exc:
        return f"[bad_input] {exc}"
    up = SESSION.put_remote(run.script.encode("ascii"), run.script_path)
    SESSION.shell.capture(f"sh {remote_paths.sh_path(run.script_path)}", run.log,
                          confirm=True)
    SESSION.journal.record("pv_run", check=kind, lib=lib, cell=cell,
                           run_dir=run_dir, workdir=workdir)
    return _dump({"kind": kind, "run_dir": run_dir, "script": run.script_path,
                  "log": run.log, "workdir": workdir,
                  "upload_verified": bool(up.get("verified", True)),
                  "next": f"read_{kind}({run_dir!r}) once it has finished; it "
                          "says so if it has not"})


@mcp.tool()
@guarded
def drc_run(lib: str, cell: str, rules: str, workdir: str | None = None,
            view: str = "layout", layer_map: str | None = None,
            defines: list[str] | None = None,
            variables: dict[str, str] | None = None, turbo: int = 4,
            label: str | None = None, confirm: bool = False) -> str:
    """Run Calibre DRC on a layout, in the background, with the designer's deck.

    rules: the Calibre DRC deck on the EDA machine (the designer's; never
    guess it). workdir: where Virtuoso runs, with its cds.lib (asked of
    Virtuoso if omitted). layer_map: for strmout, if the site needs one.
    defines: the deck's #DEFINE switches; variables: its VARIABLE settings.
    Streams the layout out, writes the control file and runs calibre -drc
    -hier, all in ~/.bifrost/pv/<label>; reads the library and writes nothing in
    it. confirm=true: it runs programs. Then read_drc(run_dir).
    """
    _reference_pdk([rules], "Calibre reads this DRC deck", "drc_run")
    return _pv_run("drc", lib, cell, rules, workdir, label, confirm, view=view,
                   layer_map=layer_map, defines=defines, variables=variables,
                   turbo=turbo)


@mcp.tool()
@guarded
def lvs_run(lib: str, cell: str, rules: str, workdir: str | None = None,
            view: str = "layout", source_view: str = "schematic",
            cdl: str | None = None, cdl_include: str | None = None,
            layer_map: str | None = None, defines: list[str] | None = None,
            variables: dict[str, str] | None = None, turbo: int = 4,
            label: str | None = None, confirm: bool = False) -> str:
    """Run Calibre LVS of a layout against its schematic, in the background.

    As drc_run, with the LVS deck. The source netlist is exported from
    source_view with si (auCdl, as Virtuoso's CDL export does); cdl_include
    is the PDK's CDL include file if the site uses one. Or give cdl, a CDL
    netlist that already exists. confirm=true: it runs programs. Then
    read_lvs(run_dir).
    """
    _reference_pdk([rules], "Calibre reads this LVS deck", "lvs_run")
    return _pv_run("lvs", lib, cell, rules, workdir, label, confirm, view=view,
                   source_view=source_view, cdl=cdl, cdl_include=cdl_include,
                   layer_map=layer_map, defines=defines, variables=variables,
                   turbo=turbo)


def _pv_read(kind: str, run_dir: str, sections: int) -> tuple[list[str], physver.RunState]:
    text = SESSION.shell.run(physver.read_command(kind, run_dir), timeout_s=120).stdout
    parts = physver.split_sections(text, sections)
    return parts, physver.parse_run_log(parts[0])


@mcp.tool()
@guarded
def read_drc(run_dir: str, block: str | None = None) -> str:
    """The DRC result: every rule with violations, most first, and the total.

    Says so if the run has not finished, or if calibre stopped (a deck that
    did not compile is not a clean layout). Name the block to record it as
    the "drc" check of its layout tier.
    """
    if not physver.PATH_RE.match(run_dir or ""):
        return "[bad_input] run_dir: the path drc_run returned"
    (log, summary, errors), state = _pv_read("drc", run_dir, 3)
    out: dict = {"run_dir": run_dir, "finished": state.finished,
                 "stages": state.stages, "problems": list(state.problems)}
    if not state.finished:
        out["note"] = "not finished (or never started): read again later"
        return _dump(out)
    if errors.strip():
        out["calibre_log_errors"] = errors.splitlines()[:20]
    out.update(physver.parse_drc(summary))
    if state.ran and out["total"] is None:
        out["problems"].append("calibre finished but wrote no DRC summary total")
    if not state.ran or out["total"] is None:
        status, headline = "incomplete", "DRC did not run to the end; no verdict"
    elif out["total"] == 0:
        status, headline = "pass", "DRC clean: no results"
    else:
        status = "fail"
        top = ", ".join(f"{v['rule']} ({v['count']})" for v in out["violations"][:5])
        headline = (f"{out['total']} DRC results in {out['rules_violated']} "
                    f"rule(s); most: {top}")
    out["status"], out["headline"] = status, headline
    out["recorded"] = _record_tier(block, "layout", "drc", status, run_dir, headline)
    return _dump(out)


@mcp.tool()
@guarded
def read_lvs(run_dir: str, block: str | None = None) -> str:
    """The LVS result: CORRECT or INCORRECT, object counts, the discrepancies.

    Also the extraction report's errors and warnings (shorts and opens show
    there). Name the block to record it as the "lvs" check of its layout
    tier.
    """
    if not physver.PATH_RE.match(run_dir or ""):
        return "[bad_input] run_dir: the path lvs_run returned"
    (log, report, ext, errors), state = _pv_read("lvs", run_dir, 4)
    out: dict = {"run_dir": run_dir, "finished": state.finished,
                 "stages": state.stages, "problems": list(state.problems)}
    if not state.finished:
        out["note"] = "not finished (or never started): read again later"
        return _dump(out)
    if errors.strip():
        out["calibre_log_errors"] = errors.splitlines()[:20]
    out.update(physver.parse_lvs(report, ext))
    result = out["result"]
    if state.ran and result == "CORRECT":
        status, headline = "pass", "LVS CORRECT"
    elif result == "INCORRECT":
        status = "fail"
        headline = "LVS INCORRECT" + (
            f": counts differ for {', '.join(out['mismatched_counts'])}"
            if out.get("mismatched_counts") else "")
    else:
        status, headline = "incomplete", f"LVS gave no verdict ({result})"
    out["status"], out["headline"] = status, headline
    out["recorded"] = _record_tier(block, "layout", "lvs", status, run_dir, headline)
    return _dump(out)


# -- Maestro (ADE Assembler) ---------------------------------------------------
@mcp.tool()
@guarded
def maestro_read(lib: str, cell: str, view: str = "maestro") -> str:
    """What a Maestro (ADE Assembler) view holds, read without changing it.

    Its tests with their enabled analyses and outputs, the global variables
    and the corners. The view is opened read-only in the live CIW and closed
    again. Anything this release does not answer is listed, not guessed.
    """
    base = f"{SESSION.cfg.remote.home}/mae/{lib}_{cell}_{view}"
    try:
        script = maestro.render_read(lib=lib, cell=cell, view=view,
                                     out_path=f"{base}.txt")
    except maestro.MaestroError as exc:
        return f"[bad_input] {exc}"
    SESSION.put_remote(script.encode("ascii"), f"{base}_read.il")
    SESSION.ciw.run(f'load(simplifyFilename("{base}_read.il"))', timeout_s=120.0)
    text = SESSION.read_remote(f"{base}.txt").text
    return _dump({"view": f"{lib}/{cell}/{view}", **maestro.parse_read(text)})


@mcp.tool()
@guarded
def maestro_run(lib: str, cell: str, view: str = "maestro",
                workdir: str | None = None, label: str | None = None,
                confirm: bool = False) -> str:
    """Run a Maestro setup in a batch Virtuoso and export its Outputs view.

    A run saves a history into the maestro view, so the library must be on
    the write allowlist: copy the cell to the scratch library first. It runs
    in the background (virtuoso -nograph), leaving the CIW and the designer's
    windows alone. workdir: where Virtuoso runs, with its cds.lib (asked of
    Virtuoso if omitted). confirm=true. Then maestro_results(run_dir).
    """
    SESSION.guard.vet_write_lib(lib)
    SESSION.guard.vet_confirm(confirm, "running Maestro, which saves a history "
                              "into the maestro view")
    label = label or f"{lib}_{cell}_{view}"
    if not re.match(r"^[A-Za-z0-9_.+-]+$", label):
        return "[bad_input] label must be one plain word"
    workdir = workdir or _virtuoso_workdir()
    if not workdir or not maestro.PATH_RE.match(workdir):
        return ("[bad_input] give workdir: the directory Virtuoso was started in, "
                "with the cds.lib it uses")
    try:
        run = maestro.plan_run(lib=lib, cell=cell, view=view,
                               run_dir=f"{SESSION.cfg.remote.home}/mae/{label}")
    except maestro.MaestroError as exc:
        return f"[bad_input] {exc}"
    up = SESSION.put_remote(run.script.encode("ascii"), run.script_path)
    SESSION.shell.capture(run.command(workdir), run.log, confirm=True)
    SESSION.journal.record("maestro_run", lib=lib, cell=cell, view=view,
                           run_dir=run.run_dir)
    return _dump({"run_dir": run.run_dir, "script": run.script_path,
                  "log": run.log, "workdir": workdir,
                  "upload_verified": bool(up.get("verified", True)),
                  "next": f"maestro_results({run.run_dir!r}) once it has "
                          "finished; it says so if it has not"})


@mcp.tool()
@guarded
def maestro_results(run_dir: str, spec: dict | None = None,
                    block: str | None = None) -> str:
    """The results of a maestro_run: every output at every corner.

    Gives each output's values per corner, its lowest and highest corner,
    Maestro's own spec and pass/fail, and with spec ({output: {"min": x}})
    the corners outside the designer's limits. A corner with no value is
    named, never a pass. Name the block to record it as the "maestro" check
    of its block_in_context tier.
    """
    if not maestro.PATH_RE.match(run_dir or ""):
        return "[bad_input] run_dir: the path maestro_run returned"
    if spec:
        try:
            vet_spec(spec)
        except ValueError as exc:
            return f"[bad_input] {exc}"
    d = remote_paths.sh_path(run_dir)
    sep = physver.SEP
    text = SESSION.shell.run(
        f"tail -5 {d}/run.log 2>/dev/null; echo {sep}; cat {d}/status.txt "
        f"2>/dev/null; echo {sep}; head -c 60000 {d}/results.csv 2>/dev/null",
        timeout_s=120).stdout
    log, status_text, csv_text = physver.split_sections(text, 3)
    state = maestro.parse_status(status_text)
    out: dict = {"run_dir": run_dir, "finished": "AGRC=" in log, **state}
    if not out["finished"]:
        out["note"] = "not finished (or never started): read again later"
        return _dump(out)
    outputs, problems = maestro.parse_csv(csv_text)
    out["problems"] = problems
    out.update(maestro.summarise(outputs, spec))
    if state.get("failed_stages") or not state["ended"] or problems:
        status = "incomplete"
        out["pass"] = False
    else:
        status = "pass" if out["pass"] else ("fail" if out["failing"] else "incomplete")
    out["status"] = status
    out["recorded"] = _record_tier(
        block, "block_in_context", "maestro", status, run_dir,
        f"{len(outputs)} outputs; failing: {', '.join(out['failing']) or 'none'}")
    return _dump(out)


# -- the optimiser ----------------------------------------------------------------
def _optimise_round(entry: dict) -> str:
    opt, bench = entry["opt"], entry["bench"]
    cands = opt.next_round()
    if not cands:
        return _dump({**opt.result(), "next": _OPT_DONE})
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    label = f"opt_{opt.name}_{opt.round}"
    table = f"{base}/{label}.txt"
    runs = [Run(c.label, temp=entry["temp"], model_files=entry["model_files"],
                desvars={**bench.supply_variables, **c.values},
                fixed=bench.fixed_variables) for c in cands]
    script = render_script(
        lib=bench.lib, cell=bench.cell, analyses=entry["analyses"],
        measures=entry["built"], runs=runs, results_dir=f"{base}/{label}",
        table_path=table, saves=entry["saves"], supplies=entry["supplies"],
        title=f"optimisation {opt.name}, round {opt.round}")
    entry["table"] = table
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, entry["built"],
                       round=opt.round, step=opt.step,
                       candidates={c.label: c.values for c in cands},
                       next=f"run_ocean({path!r}, confirm=true), poll check_sim_log, "
                            f"then optimise_step({opt.name!r})")


_OPT_DONE = ("this is a proposal, not a change: show the designer the start and "
             "the best point. If they accept it, apply the values, run "
             "testbench_script(label='confirm'), check_operating_point, then the "
             "corners and Monte Carlo again")


@mcp.tool()
@guarded
def optimise_start(name: str, bench_cell: str, analyses: dict,
                   measures: list[dict], variables: dict, spec: dict, block: str,
                   objective: dict | None = None, max_rounds: int = 20,
                   temp: float | None = None,
                   model_files: list[list[str]] | None = None) -> str:
    """Fine-tune a block that already works by moving design variables.

    Refused unless the ledger has the block cleared through block_alone: an
    optimiser on an unverified circuit finds modelling artefacts. variables:
    {"w_in": {"min": 1e-6, "max": 8e-6, "start": 2e-6, "scale": "log"}}, the
    designer's bounds, at most 6; the DUT uses them as parameter values. spec:
    {metric: {"min"/"max"}}, every metric measured by measures. objective:
    {"metric": "power_w", "goal": "min"}; without one, it centres the design
    (the largest smallest margin). Each round is one OCEAN script: run it,
    then optimise_step(name). Nothing is written to the design.
    """
    _reference_pdk(model_files, "the simulator reads these models each optimiser round", "optimise_start")
    if not re.match(r"^[A-Za-z0-9_]+$", name or ""):
        return "[bad_input] name must be one plain word"
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    status = ledger.block_status(ledger.results_from_journal(SESSION.journal), block)
    reached = status["verified_up_to"]
    if reached not in ledger.TIERS or (ledger.TIERS.index(reached)
                                       < ledger.TIERS.index("block_alone")):
        return (f"[refused] {block} is verified up to {reached}; the optimiser "
                "is for fine-tuning a block that works, so clear its operating "
                "point and block-alone tiers first (verification_status)")
    try:
        vet_spec(spec)
        variables_ = optimiser.make_variables(variables)
        goal = optimiser.vet_objective(objective)
        clash = [v.name for v in variables_
                 if v.name in bench.supply_variables or v.name in bench.fixed_variables]
        if clash:
            return f"[bad_input] {', '.join(clash)} already belong to the bench"
        built, saves, supplies = _bench_measures(bench, measures, analyses)
    except (ValueError, OceanError) as exc:
        return f"[bad_input] {exc}"
    measured = {m.name for m in built} | ({"power_w"} if supplies else set())
    unmeasured = [m for m in [*spec, *([goal["metric"]] if goal else [])]
                  if m not in measured]
    if unmeasured:
        return f"[bad_input] not measured by measures: {', '.join(unmeasured)}"
    opt = optimiser.Optimisation(name=name, bench=bench_cell, variables=variables_,
                                 spec=dict(spec), objective=goal,
                                 max_rounds=max(1, min(int(max_rounds), 40)))
    SESSION.optimisations[name] = {
        "opt": opt, "bench": bench, "analyses": dict(analyses), "built": built,
        "saves": saves, "supplies": supplies, "temp": temp, "block": block,
        "model_files": [tuple(m) for m in (model_files or [])]}
    SESSION.journal.record("optimise_start", name=name, bench=bench_cell,
                           block=block, variables=variables, spec=spec,
                           objective=goal)
    return _optimise_round(SESSION.optimisations[name])


@mcp.tool()
@guarded
def optimise_step(name: str, path: str | None = None) -> str:
    """Read a round's results, move to the best neighbour or halve the step.

    Writes the next round's script, or, when it has converged or used its
    rounds, returns the start and the best point as a proposal for the
    designer. Nothing is written to the design.
    """
    entry = SESSION.optimisations.get(name)
    if entry is None:
        return f"[not_found] no optimisation {name!r}"
    opt = entry["opt"]
    if opt.done:
        return _dump({**opt.result(), "next": _OPT_DONE})
    table = parse_table(SESSION.read_remote(path or entry["table"]).text,
                        entry["built"])
    try:
        info = opt.take(table)
    except optimiser.OptimiseError as exc:
        return f"[bad_input] {exc}"
    _learn(table, path or entry["table"])
    SESSION.journal.record("optimise_round", name=name, round=info["round"],
                           moved=info["moved"], step=info["step"],
                           best=opt.best.values if opt.best else None)
    if opt.done:
        return _dump({**opt.result(), "problems": table.problems,
                      "next": _OPT_DONE})
    out = json.loads(_optimise_round(entry))
    out.update(moved=info["moved"], best_so_far=opt.best.as_dict() if opt.best else None,
               problems=table.problems)
    return _dump(out)


@mcp.tool()
@guarded
def optimise_status(name: str) -> str:
    """Where an optimisation stands: start, best so far, every round."""
    entry = SESSION.optimisations.get(name)
    if entry is None:
        return f"[not_found] no optimisation {name!r}"
    opt = entry["opt"]
    return _dump({**opt.result(), "history": [
        {"round": h["round"], "moved": h["moved"], "step": h["step"],
         "candidates": len(h["candidates"])} for h in opt.history]})


# -- learning the circuit: surrogate, Bayesian sizing, high-sigma yield -----------
_LEARN_KIND = "surrogate_rows"


def _learn(table, source: str, bench: str = "") -> int:
    """Keep a table's completed runs as training data for its bench's model.

    The rows go into the journal, so what was learned survives a restart.
    Monte Carlo tables teach nothing here (surrogate.rows_from_table)."""
    name = table.bench or bench
    if not name:
        return 0
    rows, _ = surrogate.rows_from_table(table, source)
    if rows:
        SESSION.journal.record(_LEARN_KIND, bench=name, source=source, rows=rows)
        SESSION.surrogates.pop(name, None)
    return len(rows)


def _learned(bench: str) -> tuple[str, list[dict]]:
    """Every row learned for a bench ("lib/cell" or the cell); a re-read wins."""
    rows: dict = {}
    names: set[str] = set()
    for line in SESSION.journal.tail(200000):
        if _LEARN_KIND not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        found = str(entry.get("bench", ""))
        if entry.get("kind") != _LEARN_KIND or not (
                found == bench or found.endswith("/" + bench)):
            continue
        names.add(found)
        for row in entry.get("rows") or []:
            if isinstance(row, dict):
                rows[(found, entry.get("source"), row.get("run"))] = row
    if len(names) > 1:
        raise surrogate.SurrogateError(f"{bench} matches {sorted(names)}; give lib/cell")
    return (names.pop() if names else bench), list(rows.values())


def _surrogate(bench: str, metrics: list[str] | None,
               inputs: list[str] | None) -> tuple[Any, dict]:
    """The bench's fitted model, refitted only when the data or the ask changed."""
    name, rows = _learned(bench)
    if inputs:
        rows = [r for r in rows if all(k in r.get("inputs", {}) for k in inputs)]
    key = (len(rows), tuple(sorted(metrics or [])), tuple(sorted(inputs or [])))
    cached = SESSION.surrogates.get(name)
    if cached and cached["key"] == key:
        return cached["model"], cached["info"]
    model = surrogate.fit(name, rows, metrics)
    seen: dict[str, int] = {}
    for r in rows[-surrogate.MAX_ROWS:]:
        for k in r.get("inputs", {}):
            seen[k] = seen.get(k, 0) + 1
    used = len(rows[-surrogate.MAX_ROWS:])
    info = {"bench": name, "rows": used,
            "sources": sorted({str(r.get("source", "")) for r in rows}),
            "inputs": model.space.as_dict(),
            "left_out": sorted(k for k, n in seen.items() if n < used)}
    SESSION.surrogates[name] = {"key": key, "model": model, "info": info}
    return model, info


@mcp.tool()
@guarded
def surrogate_learn(path: str) -> str:
    """Add a results table's runs to its bench's training data.

    Tables read with read_sim_table, summarise_corners, optimise_step,
    bo_step or farm_collect are learned already; this is for one that was
    not (an older run, a sweep written by hand). Monte Carlo tables are
    refused: they vary statistical parameters they do not record.
    """
    table = parse_table(SESSION.read_remote(path).text)
    rows, why = surrogate.rows_from_table(table, path)
    if not table.bench:
        return "[bad_input] the table names no bench (no AGRES header)"
    if not rows:
        return f"[bad_input] nothing to learn: {why}"
    _learn(table, path)
    _, every = _learned(table.bench)
    return _dump({"bench": table.bench, "learned": len(rows), "rows_now": len(every)})


@mcp.tool()
@guarded
def surrogate_fit(bench: str, metrics: list[str] | None = None,
                  inputs: list[str] | None = None) -> str:
    """Fit a model of a bench to every simulation read for it, and grade it.

    Every runs table read through read_sim_table, summarise_corners,
    optimise_step, bo_step or farm_collect (or added by surrogate_learn) is
    training data: each run's design variables and corner are the inputs,
    its measures the outputs. One Gaussian process per metric (Matern 5/2,
    a length scale per input). Per metric it reports how well the model
    predicts runs it was not shown (leave-one-out R^2, and how often the
    truth fell inside its own 95 % band) and a verdict; a model that cannot
    predict held-out runs says so. A short length scale marks an input the
    metric depends on strongly. bench: "lib/cell" or the cell. inputs: use
    only runs that recorded all of these (a corner table and an optimiser's
    runs record different inputs; left_out lists those not on every run).
    """
    try:
        model, info = _surrogate(bench, metrics, inputs)
    except surrogate.SurrogateError as exc:
        return f"[not_ready] {exc}"
    quality = model.quality()
    lengths = {}
    for m, gp in model.gps.items():
        k, named = 0, {}
        for inp in model.space.inputs:
            named[inp.name] = float(min(gp.lengths[k:k + inp.width]))
            k += inp.width
        lengths[m] = named
    return _dump({**info, "quality": quality, "length_scales": lengths,
                  "skipped": model.skipped, "warnings": model.warnings(),
                  "note": ("the model is a map of the runs so far; it predicts, it "
                           "does not simulate. Use it to choose what to simulate")})


@mcp.tool()
@guarded
def surrogate_predict(bench: str, points: list[dict], metrics: list[str] | None = None,
                      inputs: list[str] | None = None) -> str:
    """Predict metrics at untried points, each with its 95 % band.

    points: [{"w_in": 4e-6, "temp": 27, "process": "tt"}, ...], a value for
    every input the model has (surrogate_fit lists them). A point outside
    the range simulated, or far from every simulated point, is flagged:
    there the number is a guess and the band is wide for a reason. A
    prediction is never a result: simulate anything you act on.
    """
    if not points or len(points) > 200:
        return "[bad_input] give 1 to 200 points"
    try:
        model, info = _surrogate(bench, metrics, inputs)
        preds = model.predict(points, metrics)
    except surrogate.SurrogateError as exc:
        return f"[bad_input] {exc}"
    quality = model.quality()
    return _dump({"bench": info["bench"], "kind": "prediction", "predictions": preds,
                  "model_verdicts": {m: q["verdict"] for m, q in quality.items()
                                     if not metrics or m in metrics},
                  "note": "predictions from the model, not simulations"})


def _learning_setup(name: str, bench_cell: str, analyses: dict, measures: list[dict],
                    spec: dict, block: str, wanted: list[str], names: list[str],
                    what: str):
    """The fences every learning job shares; an entry, or the refusal."""
    if not re.match(r"^[A-Za-z0-9_]+$", name or ""):
        return "[bad_input] name must be one plain word"
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    status = ledger.block_status(ledger.results_from_journal(SESSION.journal), block)
    reached = status["verified_up_to"]
    if reached not in ledger.TIERS or (ledger.TIERS.index(reached)
                                       < ledger.TIERS.index("block_alone")):
        return (f"[refused] {block} is verified up to {reached}; {what} is for a "
                "block that works, so clear its operating point and block-alone "
                "tiers first (verification_status)")
    try:
        vet_spec(spec)
        clash = [n for n in names
                 if n in bench.supply_variables or n in bench.fixed_variables]
        if clash:
            return f"[bad_input] {', '.join(clash)} already belong to the bench"
        built, saves, supplies = _bench_measures(bench, measures, analyses)
    except (ValueError, OceanError) as exc:
        return f"[bad_input] {exc}"
    measured = {m.name for m in built} | ({"power_w"} if supplies else set())
    unmeasured = [m for m in [*spec, *wanted] if m not in measured]
    if unmeasured:
        return f"[bad_input] not measured by measures: {', '.join(unmeasured)}"
    return {"bench": bench, "analyses": dict(analyses), "built": built, "saves": saves,
            "supplies": supplies, "block": block}


def _learning_round(entry: dict, kind: str, cands, **extra) -> str:
    job, bench = entry["job"], entry["bench"]
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    label = f"{kind}_{job.name}_{job.round}"
    table = f"{base}/{label}.txt"
    runs = [Run(c.label, temp=entry["temp"], model_files=entry["model_files"],
                desvars={**bench.supply_variables, **c.values},
                fixed=bench.fixed_variables) for c in cands]
    script = render_script(
        lib=bench.lib, cell=bench.cell, analyses=entry["analyses"],
        measures=entry["built"], runs=runs, results_dir=f"{base}/{label}",
        table_path=table, saves=entry["saves"], supplies=entry["supplies"],
        title=f"{kind} {job.name}, round {job.round}")
    entry["table"] = table
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, entry["built"], round=job.round,
                       **extra, next=f"run_ocean({path!r}, confirm=true), poll "
                                     f"check_sim_log, then {kind}_step({job.name!r})")


_BO_DONE = _OPT_DONE


def _bo_round(entry: dict) -> str:
    bo = entry["job"]
    cands = bo.next_batch()
    if not cands:
        return _dump({**bo.result(), "next": _BO_DONE})
    why = bo.history[-1].get("why", "") if bo.history else ""
    return _learning_round(entry, "bo", cands, why=why, simulations_so_far=bo.sims,
                           candidates={c.label: c.values for c in cands})


@mcp.tool()
@guarded
def bo_start(name: str, bench_cell: str, analyses: dict, measures: list[dict],
             variables: dict, spec: dict, block: str, objective: dict | None = None,
             max_sims: int = 40, batch: int = 4, seed: int = 0,
             temp: float | None = None,
             model_files: list[list[str]] | None = None) -> str:
    """Size a working block by Bayesian optimisation: fewer simulations.

    The same fences, bounds, spec, objective and meaning of better as
    optimise_start (refused unless the block is cleared through
    block_alone; at most 6 variables). The first script runs the start
    point and a Latin hypercube; each later one runs batch points chosen
    on a model of every run so far: first those most likely to meet the
    spec, then the best expected improvement of the objective (or, without
    one, of the smallest margin). It stops at max_sims or when nothing is
    expected to improve. Ends in a proposal, and the proposal is a point
    that was simulated, never a prediction. Nothing is written to the design.
    """
    _reference_pdk(model_files, "the simulator reads these models each round", "bo_start")
    try:
        variables_ = optimiser.make_variables(variables)
        goal = optimiser.vet_objective(objective)
    except optimiser.OptimiseError as exc:
        return f"[bad_input] {exc}"
    entry = _learning_setup(name, bench_cell, analyses, measures, spec, block,
                            [goal["metric"]] if goal else [],
                            [v.name for v in variables_], "Bayesian sizing")
    if isinstance(entry, str):
        return entry
    try:
        bo = bayesopt.BayesOpt(name=name, bench=bench_cell, variables=variables_,
                               spec=dict(spec), objective=goal,
                               max_sims=max(8, min(int(max_sims), 200)),
                               batch=max(1, min(int(batch), 8)), seed=int(seed))
    except optimiser.OptimiseError as exc:
        return f"[bad_input] {exc}"
    entry.update(job=bo, temp=temp, model_files=[tuple(m) for m in (model_files or [])])
    SESSION.bayes[name] = entry
    SESSION.journal.record("bo_start", name=name, bench=bench_cell, block=block,
                           variables=variables, spec=spec, objective=goal,
                           max_sims=bo.max_sims, batch=bo.batch, seed=bo.seed)
    return _bo_round(entry)


@mcp.tool()
@guarded
def bo_step(name: str, path: str | None = None) -> str:
    """Read a round's results, refit the model, and write the next round.

    When it has converged or used its simulations, returns the start and the
    best simulated point as a proposal for the designer.
    """
    entry = SESSION.bayes.get(name)
    if entry is None:
        return f"[not_found] no Bayesian sizing {name!r}"
    bo = entry["job"]
    if bo.done:
        return _dump({**bo.result(), "next": _BO_DONE})
    where = path or entry["table"]
    table = parse_table(SESSION.read_remote(where).text, entry["built"])
    try:
        info = bo.take(table)
    except optimiser.OptimiseError as exc:
        return f"[bad_input] {exc}"
    _learn(table, where)
    best = bo.best
    SESSION.journal.record("bo_round", name=name, round=info["round"],
                           sims=info["sims"], best=best.values if best else None)
    if bo.done:
        return _dump({**bo.result(), "problems": table.problems, "next": _BO_DONE})
    out = json.loads(_bo_round(entry))
    out.update(best_so_far=best.as_dict() if best else None, problems=table.problems)
    return _dump(out)


@mcp.tool()
@guarded
def bo_status(name: str) -> str:
    """Where a Bayesian sizing stands: start, best so far, why each round."""
    entry = SESSION.bayes.get(name)
    if entry is None:
        return f"[not_found] no Bayesian sizing {name!r}"
    return _dump({**entry["job"].result(), "history": entry["job"].history})


_HS_DONE = ("an estimate, not a bound: quote the failure rate with its interval "
            "and its assumptions. The default yield statement stays "
            "summarise_monte_carlo's exact lower bound")


def _hs_round(entry: dict) -> str:
    hs = entry["job"]
    cands = hs.next_batch()
    if not cands:
        return _dump({**hs.result(), "next": _HS_DONE})
    last = hs.history[-1] if hs.history else {}
    return _learning_round(entry, "high_sigma", cands, stage=hs.stage,
                           why=last.get("why", "importance samples"), runs=len(cands),
                           simulations_so_far=hs.sims,
                           nearest_failure_sigma_model=(hs.nearest[-1] if hs.nearest
                                                        else None))


@mcp.tool()
@guarded
def high_sigma_start(name: str, bench_cell: str, analyses: dict,
                     measures: list[dict], variations: dict, spec: dict, block: str,
                     max_sims: int = 3000, batch: int = 250, target: float = 0.1,
                     seed: int = 0, temp: float | None = None,
                     model_files: list[list[str]] | None = None) -> str:
    """Estimate a rare failure rate (5 to 7 sigma) by importance sampling.

    Opt-in: the default yield statement is summarise_monte_carlo's exact
    bound, which cannot reach rare failures in a practical number of runs.
    variations: the design variables the DUT uses to inject variation (an
    offset source in series with an input, a threshold shift, a current
    factor), each {"nominal": x, "sigma": s}, at most 12; each run sets
    nominal + sigma * xi with xi standard normal. It explores (nominal,
    axes, shells to 7 sigma), finds the most probable failure points on a
    model of the runs, then samples around them, every sample simulated and
    weighted exactly. It stops when the 95 % interval is within target of
    the estimate, or at max_sims. The result is labelled an estimate, with
    its interval, sigma equivalent, the regions sampled and its assumptions.
    Refused unless the block is cleared through block_alone.
    """
    _reference_pdk(model_files, "the simulator reads these models each round",
                   "high_sigma_start")
    try:
        variations_ = highsigma.make_variations(variations)
    except highsigma.HighSigmaError as exc:
        return f"[bad_input] {exc}"
    entry = _learning_setup(name, bench_cell, analyses, measures, spec, block, [],
                            [v.name for v in variations_], "a high-sigma estimate")
    if isinstance(entry, str):
        return entry
    try:
        hs = highsigma.HighSigma(name=name, bench=bench_cell, variations=variations_,
                                 spec=dict(spec), max_sims=max(600, min(int(max_sims), 20000)),
                                 batch=max(50, min(int(batch), 500)),
                                 target=float(target), seed=int(seed))
    except (highsigma.HighSigmaError, ValueError) as exc:
        return f"[bad_input] {exc}"
    entry.update(job=hs, temp=temp, model_files=[tuple(m) for m in (model_files or [])])
    SESSION.high_sigma[name] = entry
    SESSION.journal.record("high_sigma_start", name=name, bench=bench_cell, block=block,
                           variations=variations, spec=spec, max_sims=hs.max_sims,
                           seed=hs.seed)
    return _hs_round(entry)


@mcp.tool()
@guarded
def high_sigma_step(name: str, path: str | None = None) -> str:
    """Read a high-sigma round's results and write the next round.

    Exploring rounds refine where the failures are; sampling rounds add
    weighted samples. When done, returns the estimate, its 95 % interval,
    the sigma equivalent and the assumptions it rests on.
    """
    entry = SESSION.high_sigma.get(name)
    if entry is None:
        return f"[not_found] no high-sigma run {name!r}"
    hs = entry["job"]
    if hs.done:
        return _dump({**hs.result(), "next": _HS_DONE})
    table = parse_table(SESSION.read_remote(path or entry["table"]).text,
                        entry["built"])
    try:
        info = hs.take(table)
    except highsigma.HighSigmaError as exc:
        return f"[bad_input] {exc}"
    est = hs.estimate()
    SESSION.journal.record("high_sigma_round", name=name, **info,
                           failure_probability=est["failure_probability"],
                           ci95=est["ci95"])
    if hs.done:
        return _dump({**hs.result(), "problems": table.problems, "next": _HS_DONE})
    out = json.loads(_hs_round(entry))
    out.update(estimate_so_far=est, problems=table.problems)
    return _dump(out)


@mcp.tool()
@guarded
def high_sigma_status(name: str) -> str:
    """Where a high-sigma run stands: stage, regions, estimate so far."""
    entry = SESSION.high_sigma.get(name)
    if entry is None:
        return f"[not_found] no high-sigma run {name!r}"
    return _dump({**entry["job"].result(), "history": entry["job"].history})


# ------------------------------------------------------------------ missions
class _OceanRounds:
    """A mission's rounds as OCEAN scripts on the box: its mission.Runner.

    Each channel step (put a script and start it, read a log, read a table)
    holds the session lock, so it never lands in the middle of a tool. Every
    file name carries a tag of this launch: a log an earlier mission of the
    same name left behind, already ending in AG_OCEAN_DONE, is never read as
    this round's."""

    def __init__(self, name: str, entry: dict, corners: list[Run] | None,
                 conditions: list[Run] | None = None) -> None:
        self.name, self.entry, self.corners = name, entry, corners
        #: A high-sigma mission's corners: each candidate runs at its own.
        self.conditions = {r.label: r for r in conditions or []}
        self.base = f"{SESSION.cfg.remote.home}/sim/{entry['bench'].cell}"
        self.tag = secrets.token_hex(2)
        self.last: dict | None = None

    def _start(self, label: str, runs: list[Run], title: str) -> dict:
        e, bench = self.entry, self.entry["bench"]
        stem = f"{self.base}/{label}_{self.tag}"
        files = {"label": label, "script": f"{stem}.ocn", "table": f"{stem}.txt",
                 "log": f"{stem}.log"}
        script = render_script(
            lib=bench.lib, cell=bench.cell, analyses=e["analyses"], measures=e["built"],
            runs=runs, results_dir=stem, table_path=files["table"], saves=e["saves"],
            supplies=e["supplies"], title=title)
        with SESSION.lock:
            upload = SESSION.put_remote(script.encode("ascii"), files["script"])
            if not upload.get("verified", True):
                raise mission.MissionError(f"{files['script']} did not arrive intact")
            started = SESSION.skill.run_ocean(files["script"], files["log"], confirm=True)
        if started.status == "DRYRUN":
            raise mission.MissionError("dry run is on, so nothing was simulated")
        if not started.ok:
            raise mission.MissionError(f"OCEAN did not start: {started.text[:300]}")
        self.last = files
        return files

    def _run(self, cand) -> Run:
        e, bench = self.entry, self.entry["bench"]
        corner = self.conditions.get(getattr(cand, "corner", ""))
        if corner is not None:
            return dataclasses.replace(corner, label=cand.label,
                                       desvars={**corner.desvars, **cand.values})
        return Run(cand.label, temp=e["temp"], model_files=e["model_files"],
                   desvars={**bench.supply_variables, **cand.values},
                   fixed=bench.fixed_variables)

    def submit(self, label: str, candidates: list) -> dict:
        runs = [self._run(c) for c in candidates]
        return self._start(label, runs, f"mission {self.name}, {label}")

    def submit_verify(self, label: str, values: dict[str, float]) -> dict:
        runs = [dataclasses.replace(r, desvars={**r.desvars, **values})
                for r in self.corners or []]
        return self._start(label, runs,
                           f"mission {self.name}, the best point at {len(runs)} corners")

    def poll(self, files: dict) -> mission.Poll:
        with SESSION.lock:
            text = SESSION.read_remote(files["log"]).text
        health = check_run_log(text)
        trouble = "; ".join(f.message for f in health.findings if f.severity == "high")
        return mission.Poll(health.finished, health.usable,
                            health.waiting_for_licence, trouble)

    def collect(self, files: dict):
        with SESSION.lock:
            text = SESSION.read_remote(files["table"]).text
            table = parse_table(text, self.entry["built"])
            _learn(table, files["table"])
        return table


#: The longest one mission_status call holds its reply, and how often it looks.
MISSION_WAIT_S = 600.0
_MISSION_TICK_S = 1.0
_CORNER_KEYS = ("processes", "temps", "supply_tolerance", "supply_values", "max_runs")


def _mission_corners(corners: dict, bench) -> list[Run]:
    unknown = sorted(set(corners) - set(_CORNER_KEYS))
    if unknown:
        raise OceanError(f"corners takes {', '.join(_CORNER_KEYS)}, not "
                         f"{', '.join(unknown)}")
    runs = expand_pvt(processes=corners.get("processes") or {},
                      temps=corners.get("temps") or [],
                      variables=bench.supply_variables,
                      supply_tolerance=corners.get("supply_tolerance"),
                      supply_values=corners.get("supply_values"),
                      max_runs=int(corners.get("max_runs", 100)))
    for run in runs:
        run.fixed = bench.fixed_variables
    return runs


def _mission_event(event: dict) -> None:
    """Every event of every mission goes into the journal, as it happens."""
    entry = dict(event)
    entry["event"] = entry.pop("kind")
    SESSION.journal.record("mission_event", **entry)


def _mission_next(m: mission.Mission) -> str:
    name = repr(m.name)
    if m.state == "running":
        return (f"mission_status({name}, wait_s={MISSION_WAIT_S:.0f}) waits for a "
                "checkpoint or the end; nothing else needs a call meanwhile")
    if m.state == "checkpoint":
        return (f"put the question to the designer, then mission_continue({name}, "
                f"more_sims=..., more_minutes=..., confirm=true) or mission_stop({name})")
    if m.state == "done" and m.outcome == "proposal":
        return _OPT_DONE
    if m.state == "done" and m.outcome == "estimate":
        return _HS_DONE
    if m.state == "done" and m.engine.kind == "yield":
        return ("put the question to the designer: each verdict in result says why "
                "there is no estimate to quote there")
    if m.state == "done":
        return "put the question to the designer: the bounds, the spec or a corner needs them"
    if m.state == "failed":
        return ("nothing was written to the design. journal_tail shows each event; "
                "check_sim_log on the last round's log says what the simulator said")
    return f"nothing was written to the design; mission_start({name}, ...) searches afresh"


def _mission_view(m: mission.Mission, events: int = 10) -> dict:
    out = m.status(events=max(0, min(int(events), mission.EVENTS_KEPT)))
    last = getattr(m.runner, "last", None)
    if last:
        out["last_round_files"] = dict(last)
    out["next"] = _mission_next(m)
    return out


@mcp.tool()
@guarded
def mission_start(name: str, bench_cell: str, analyses: dict, measures: list[dict],
                  variables: dict, spec: dict, block: str,
                  objective: dict | None = None, method: str = "bayes",
                  budget: dict | None = None, corners: dict | None = None,
                  batch: int = 4, seed: int = 0, temp: float | None = None,
                  model_files: list[list[str]] | None = None,
                  licence_wait_minutes: float = 10.0, confirm: bool = False) -> str:
    """Hand over a whole sizing job: the server runs every round itself.

    Takes what bo_start (method "bayes") or optimise_start (method
    "pattern") takes, with the same fences: refused unless the ledger has
    the block cleared through block_alone. budget: {"sims": 60, "minutes":
    120}, 8 to 400 simulations and 1 to 1440 minutes of running time.
    corners: {"processes": {"tt": [[model file, "tt"]], ...}, "temps":
    [-40, 27, 125]}, with supply_tolerance or supply_values and max_runs
    as in pvt_script: the best point is then run once at every corner,
    outside the budget. That checks a proposal; it is not a verification
    tier. confirm=true: it starts simulations on its own.

    Returns at once. A thread writes each round's script, starts it,
    follows its log and reads its table, as run_ocean, check_sim_log and
    bo_step would by hand. It stops at a checkpoint to ask (the budget is
    spent and the spec is not met; two rounds in a row with no usable
    number; a licence wait longer than licence_wait_minutes) and ends in a
    proposal or a question. Nothing is written to the design. Then
    mission_status(name, wait_s=600).
    """
    try:
        names = [v.name for v in optimiser.make_variables(variables)]
        goal = optimiser.vet_objective(objective)
        budget_ = mission.make_budget(budget)
        if method not in mission.METHODS:
            raise mission.MissionError(f"method is one of {', '.join(mission.METHODS)}")
        wait = mission.number(licence_wait_minutes, "licence_wait_minutes")
        if not 0 < wait <= mission.MAX_MINUTES:
            raise mission.MissionError("licence_wait_minutes: above 0, at most "
                                       f"{mission.MAX_MINUTES:.0f}")
    except (optimiser.OptimiseError, mission.MissionError) as exc:
        return f"[bad_input] {exc}"
    entry = _learning_setup(name, bench_cell, analyses, measures, spec, block,
                            [goal["metric"]] if goal else [], names, "a mission")
    if isinstance(entry, str):
        return entry
    current = SESSION.missions.get(name)
    if current is not None and current.state not in mission.ENDED:
        return (f"[refused] mission {name} is {current.state}: mission_stop it first, "
                "or use another name")
    corner_runs = None
    if corners is not None:
        try:
            corner_runs = _mission_corners(corners, entry["bench"])
        except (OceanError, TypeError, ValueError) as exc:
            return f"[bad_input] corners: {exc}"
    try:
        sizing = mission.make_sizing(method, name=name, bench=bench_cell,
                                     variables=variables, spec=spec, objective=objective,
                                     budget=budget_, batch=batch, seed=seed)
    except mission.MissionError as exc:
        return f"[bad_input] {exc}"
    if SESSION.guard.dry_run:
        return "[refused] dry run is on: a mission's simulations would not run"
    SESSION.guard.vet_confirm(confirm, "a mission, which starts simulations on its own,")
    _reference_pdk(model_files, "the simulator reads these models each round of a "
                   "mission", "mission_start")
    for corner, files in ((corners or {}).get("processes") or {}).items():
        _reference_pdk(files, f"the simulator reads these models at the {corner} corner",
                       "mission_start")
    entry.update(temp=temp, model_files=[tuple(m) for m in (model_files or [])])
    m = mission.Mission(name, sizing, spec, budget_,
                        _OceanRounds(name, entry, corner_runs),
                        verify=corner_runs is not None, licence_wait_minutes=wait,
                        on_event=_mission_event)
    SESSION.missions[name] = m
    SESSION.journal.record("mission_start", name=name, bench=bench_cell, block=block,
                           method=method, variables=variables, spec=spec, objective=goal,
                           budget=budget_.as_dict(), batch=batch, seed=seed,
                           corners=[r.label for r in corner_runs] if corner_runs else None)
    m.start()
    mission.launch(m)
    return _dump(_mission_view(m, events=1))


@mcp.tool()
@guarded
def high_sigma_mission(name: str, bench_cell: str, analyses: dict, measures: list[dict],
                       variations: dict, spec: dict, block: str,
                       corners: dict | None = None, budget: dict | None = None,
                       batch: int = 250, target: float = 0.1, seed: int = 0,
                       temp: float | None = None,
                       model_files: list[list[str]] | None = None,
                       licence_wait_minutes: float = 10.0, confirm: bool = False) -> str:
    """Hand over a whole high-sigma estimate: the server runs every round itself.

    Takes what high_sigma_start takes, with the same fences: refused unless
    the ledger has the block cleared through block_alone. corners, as in
    mission_start ({"processes": {"ss": [[model file, "ss"]], ...},
    "temps": [-40, 125]}, with supply_tolerance or supply_values and
    max_runs), make one estimate per corner, at most 20, all in the same
    rounds: one script a round. Without corners it estimates at temp and
    model_files. budget: {"sims", "minutes"} for the whole mission; by
    default 3,000 simulations a corner, at least each corner's exploring
    runs and 500 samples, at most 100,000. confirm=true: it starts
    simulations on its own.

    Returns at once. Like mission_start it stops at checkpoints to ask (the
    budget spent before every interval is within target; two rounds in a
    row in which a corner's runs gave no number; a long licence wait) and
    ends in an estimate, labelled one, with its interval, sigma equivalent
    and assumptions (the worst corner first), or a question. A round in
    which no run of a corner produced a number is dropped, not counted as
    failures. Nothing is written to the design. Then mission_status(name,
    wait_s=600).
    """
    try:
        wait = mission.number(licence_wait_minutes, "licence_wait_minutes")
        if not 0 < wait <= mission.MAX_MINUTES:
            raise mission.MissionError("licence_wait_minutes: above 0, at most "
                                       f"{mission.MAX_MINUTES:.0f}")
        variations_ = highsigma.make_variations(variations)
    except (highsigma.HighSigmaError, mission.MissionError) as exc:
        return f"[bad_input] {exc}"
    if corners is not None and (temp is not None or model_files):
        return ("[bad_input] give corners, or temp and model_files, not both: each "
                "corner has its own temperature and models")
    entry = _learning_setup(name, bench_cell, analyses, measures, spec, block, [],
                            [v.name for v in variations_], "a high-sigma estimate")
    if isinstance(entry, str):
        return entry
    current = SESSION.missions.get(name)
    if current is not None and current.state not in mission.ENDED:
        return (f"[refused] mission {name} is {current.state}: mission_stop it first, "
                "or use another name")
    corner_runs = None
    if corners is not None:
        try:
            corner_runs = _mission_corners(corners, entry["bench"])
        except (OceanError, TypeError, ValueError) as exc:
            return f"[bad_input] corners: {exc}"
    try:
        engine = mission.make_estimating(
            name=name, bench=bench_cell, variations=variations, spec=spec,
            conditions=[r.label for r in corner_runs] if corner_runs else None,
            batch=max(50, min(int(batch), 500)), target=float(target), seed=int(seed))
        budget_ = mission.estimate_budget(budget, engine)
    except (mission.MissionError, TypeError, ValueError) as exc:
        return f"[bad_input] {exc}"
    if SESSION.guard.dry_run:
        return "[refused] dry run is on: a mission's simulations would not run"
    SESSION.guard.vet_confirm(confirm, "a high-sigma mission, which starts simulations "
                              "on its own,")
    _reference_pdk(model_files, "the simulator reads these models each round of a "
                   "mission", "high_sigma_mission")
    for corner, files in ((corners or {}).get("processes") or {}).items():
        _reference_pdk(files, f"the simulator reads these models at the {corner} corner",
                       "high_sigma_mission")
    entry.update(temp=temp, model_files=[tuple(m) for m in (model_files or [])])
    m = mission.Mission(name, engine, spec, budget_,
                        _OceanRounds(name, entry, None, conditions=corner_runs),
                        licence_wait_minutes=wait, on_event=_mission_event)
    SESSION.missions[name] = m
    SESSION.journal.record("high_sigma_mission", name=name, bench=bench_cell, block=block,
                           variations=variations, spec=spec, budget=budget_.as_dict(),
                           batch=engine.jobs[next(iter(engine.jobs))].batch,
                           target=float(target), seed=int(seed),
                           corners=[r.label for r in corner_runs] if corner_runs else None)
    m.start()
    mission.launch(m)
    return _dump(_mission_view(m, events=1))


@mcp.tool()
@guarded
async def mission_status(name: str = "", wait_s: float = 0.0, events: int = 10,
                         ctx: Context | None = None) -> str:
    """Where a mission stands; without a name, every mission in one line each.

    wait_s (at most 600) holds the reply while the mission runs, until it
    reaches a checkpoint or its end: one call instead of a poll a round.
    events: how many of its latest events (rounds, checkpoints) to show.
    """
    if not name:
        return _dump({"missions": [
            {"name": m.name, "kind": m.engine.kind, "state": m.state, "stage": m.stage,
             **({"question": m.question["why"]} if m.question else {})}
            for m in list(SESSION.missions.values())]})
    m = SESSION.missions.get(name)
    if m is None:
        return f"[not_found] no mission {name!r}"
    try:
        wait = min(max(float(wait_s), 0.0), MISSION_WAIT_S)
    except (TypeError, ValueError):
        return "[bad_input] wait_s is a number of seconds"
    started = time.monotonic()
    while m.state == "running":
        left = wait - (time.monotonic() - started)
        if left <= 0:
            break
        # Woken the moment the mission leaves "running" (a checkpoint or its
        # end), not at the next tick, which only paces the progress reports;
        # off the event loop, so stop and mission_stop still get through.
        await asyncio.to_thread(m.wait, min(_MISSION_TICK_S, left))
        if ctx is not None:
            # Keeps the call alive where the client counts progress as life.
            await ctx.report_progress(min(time.monotonic() - started, wait), wait)
    return _dump(_mission_view(m, events))


@mcp.tool()
@guarded
def mission_continue(name: str, more_sims: int = 0, more_minutes: float = 0.0,
                     confirm: bool = False) -> str:
    """Go on from a checkpoint, with more budget if the designer gives it.

    At a budget checkpoint give more_sims or more_minutes (a mission's limits
    still hold: 400 simulations for sizing, 100,000 for high-sigma, and 1440
    minutes). At a licence checkpoint it waits again; at a failing one it
    runs the next round.
    """
    m = SESSION.missions.get(name)
    if m is None:
        return f"[not_found] no mission {name!r}"
    if m.state != "checkpoint":
        return f"[refused] mission {name} is {m.state}, not waiting at a checkpoint"
    SESSION.guard.vet_confirm(confirm, "going on with a mission, which starts "
                              "simulations on its own,")
    try:
        m.resume(more_sims, more_minutes)
    except mission.MissionError as exc:
        return f"[bad_input] {exc}"
    SESSION.journal.record("mission_continue", name=name, more_sims=more_sims,
                           more_minutes=more_minutes)
    mission.launch(m)
    return _dump(_mission_view(m, events=1))


@mcp.tool()
@guarded
def mission_stop(name: str) -> str:
    """End a mission now. Its best point so far stays in mission_status.

    A round in flight is left to finish on the box and is not read.
    """
    m = SESSION.missions.get(name)
    if m is None:
        return f"[not_found] no mission {name!r}"
    if m.state not in mission.ENDED:
        m.stop()
        SESSION.journal.record("mission_stop", name=name)
    return _dump(_mission_view(m, events=1))


@mcp.tool()
@guarded
def small_signal(lib: str, cell: str, inputs: list[str], output: str,
                 op_table: str | None = None, load_cap: str | None = None,
                 caps: bool = True, ground: list[str] | None = None,
                 values: dict | None = None, view: str = "schematic") -> str:
    """A schematic's transfer function as formulas: what sets its gain, poles and zeros.

    Every transistor becomes its small-signal model (gm, gmb, gds and, with
    caps, Cgs, Cgd, Cdb, Csb); supplies and bias inputs are AC ground; the
    nodal equations are solved symbolically for Vout/Vin. inputs: one net
    (single-ended) or two (differential: the first gets +vin/2). Matched
    devices share symbols, so the answer reads gm_M1/(gds_M1 + gds_M3).

    Give op_table, the file examples/ocean/oppoint.ocn writes (the one
    check_operating_point reads), for numbers: the DC gain and its formula,
    every pole and zero exactly, each with the shortest formula within 10 % of
    it, and this linear model's unity-gain frequency and phase margin. Without
    it the formulas are exact and uncut. load_cap puts a capacitor on the
    output ("2p"); values sets any symbol ({"C0": 1e-12}); ground names more
    AC-ground nets. Reads only. Needs sympy: pip install 'bifrost-mcp[symbolic]'.
    """
    circuit, _ = SESSION.read_circuit(lib, cell, view)
    op = None
    if op_table:
        op = parse_op_table(SESSION.read_remote(op_table).text)
        if not op:
            return (f"[bad_input] no OP lines in {op_table}: run "
                    "examples/ocean/oppoint.ocn for this cell first")
    cl = verify_mod.parse_si(load_cap) if load_cap else None
    if load_cap and cl is None:
        return f"[bad_input] load_cap {load_cap!r} is not a capacitance"
    result = smallsignal_mod.analyse(
        circuit, list(inputs), output, op=op, caps=caps, load_cap=cl, ground=ground,
        values=values, roles=device_roles(circuit))
    result = {"circuit": f"{lib}/{cell}/{view}", **result}
    if op_table:
        result["operating_point"] = op_table
    SESSION.journal.record("small_signal", circuit=result["circuit"], inputs=list(inputs),
                           output=output, gain=result.get("dc_gain", {}).get("approx"))
    return _dump(result)


# -- gm/ID ------------------------------------------------------------------------

@mcp.tool()
@guarded
def gmid_characterise(model: str, polarity: str, lengths: list[float], vdd: float,
                      model_files: list[list[str]], width: float = 1e-6,
                      vds: list[float] | float | None = None,
                      vsb: list[float] | float = 0.0, step: float = 0.01,
                      temp: float = 27.0,
                      extra_params: dict[str, float] | None = None,
                      op_path: str = "M0",
                      op_names: dict[str, list[str]] | None = None,
                      label: str | None = None) -> str:
    """Write a one-device netlist and the OCEAN that characterises it for gm/ID.

    model: the device's model or subcircuit name in the designer's PDK;
    polarity "n" or "p". VGS is swept from 0 to vdd in steps of step at every
    combination of lengths (m), vds (default vdd/2) and vsb (default 0), all
    magnitudes. model_files: [[path, section]], the designer's; never guess.
    extra_params: other instance parameters, e.g. {"nf": 1}. op_path: where
    the operating point lives (M0; for a subcircuit model the device inside
    it, e.g. M0.main). op_names: other names for id, gm, gds, cgg, vth, vdsat.
    Run it with run_ocean, check_sim_log, then load_gmid_table. The table
    stays on the EDA machine and in this session; it is never saved locally.
    """
    _reference_pdk(model_files, "the simulator characterises the device on these models", "gmid_characterise")
    label = label or f"{model}_{polarity}"
    if not re.match(r"^[A-Za-z0-9_.+-]+$", label or ""):
        return "[bad_input] label must be one plain word"
    base = f"{SESSION.cfg.remote.home}/gmid/{label}"
    net_path = f"{base}/netlist/netlist"
    table = f"{base}.txt"
    try:
        sweep = gmid.make_sweep(lengths=lengths, vdd=vdd, vds=vds, vsb=vsb,
                                step=step)
        text = gmid.netlist(model, polarity, extra=extra_params, op_path=op_path)
        script = gmid.render_characterisation(
            netlist_path=net_path, results_dir=f"{base}/results",
            table_path=table, model=model, polarity=polarity, width=width,
            sweep=sweep, model_files=[tuple(m) for m in (model_files or [])],
            temp=temp, op_path=op_path, op_names=op_names)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    net_up = SESSION.put_remote(text.encode("ascii"), net_path)
    path = f"{base}.ocn"
    up = SESSION.put_remote(script.encode("ascii"), path)
    return _dump({
        "netlist": net_path, "script": path, "results_table": table,
        "sweeps": len(sweep.runs()), "points_per_sweep": sweep.points,
        "upload_verified": bool(net_up.get("verified", True)
                                and up.get("verified", True)),
        "next": (f"run_ocean({path!r}, confirm=true), poll check_sim_log, then "
                 f"load_gmid_table({table!r})")})


def _gmid_table(name: str):
    table = SESSION.gmid.get(name)
    if table is None:
        known = ", ".join(SESSION.gmid) or "none yet"
        raise KeyError(f"no gm/ID table {name!r} in this session ({known}); "
                       "load_gmid_table first")
    return table


@mcp.tool()
@guarded
def load_gmid_table(path: str, name: str | None = None) -> str:
    """Read a gm/ID table into this session, and say what it covers.

    name defaults to the device's model name. Only the summary is returned:
    each curve's length, VDS, VSB and the gm/ID range it reaches. Then
    gmid_explore for the trade-offs and gmid_size for a device.
    """
    try:
        table = gmid.parse(SESSION.read_remote(path).text, source=path)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    name = name or table.device
    SESSION.gmid[name] = table
    SESSION.journal.record("gmid_table", name=name, path=path,
                           device=table.device, curves=len(table.curves))
    return _dump({"name": name, **gmid.summary(table)})


@mcp.tool()
@guarded
def gmid_explore(table: str, gm_ids: list[float] | None = None,
                 lengths: list[float] | None = None, vds: float | None = None,
                 vsb: float | None = None) -> str:
    """The trade-off for choosing a device's gm/ID and length.

    Per characterised length and per gm/ID (default 5 to 22/V): current
    density (uA/um), intrinsic gain gm/gds, fT, VDSAT and VGS. Choosing is
    the designer's: noise and efficiency want high gm/ID, speed and matching
    of mirrors want it low, gain wants long L.
    """
    try:
        return _dump(gmid.explore(_gmid_table(table), gm_ids=gm_ids,
                                  lengths=lengths, vds=vds, vsb=vsb))
    except KeyError as exc:
        return f"[not_found] {exc.args[0]}"
    except OceanError as exc:
        return f"[bad_input] {exc}"


@mcp.tool()
@guarded
def gmid_size(table: str, l: float, gm_id: float, gm: float | None = None,
              id: float | None = None, vds: float | None = None,
              vsb: float | None = None, instance: str | None = None) -> str:
    """Width and operating point for a device that needs gm (or id) at a gm/ID.

    l must be a characterised length. Gives W, ID, gm, gds and ro, Cgg, fT,
    gm/gds, VGS and VDSAT, read from the table at that gm/ID (interpolated
    within the curve, never across lengths). With instance, also the plan
    entry for check_operating_point, so the built circuit is checked against
    this choice.
    """
    try:
        out = gmid.size(_gmid_table(table), l=l, gm_id=gm_id, gm=gm, id=id,
                        vds=vds, vsb=vsb)
    except KeyError as exc:
        return f"[not_found] {exc.args[0]}"
    except OceanError as exc:
        return f"[bad_input] {exc}"
    if instance:
        out["plan"] = {instance: out["plan"]}
    return _dump(out)


@mcp.tool()
@guarded
def pvt_script(bench_cell: str, analyses: dict, measures: list[dict],
               processes: dict[str, list[list[str]]], temps: list[float],
               supply_tolerance: float | None = None,
               supply_values: dict[str, list[float]] | None = None,
               max_runs: int = 100, label: str = "pvt") -> str:
    """Write the OCEAN for every PVT corner of a bench, as one script.

    processes: {"tt": [[model file, "tt"]], "ss": [[model file, "ss"]], ...},
    the designer's own model files and sections, which stay on their box.
    temps: e.g. [-40, 27, 125]. The supply moves with supply_tolerance (0.1
    runs every supply at -10 %, nominal and +10 %) or through supply_values
    ({"v_VDD": [0.81, 0.99]}); every supply is a design variable of the bench.
    Every combination is one run, refused beyond max_runs. Measures as for
    testbench_script, except settled transient reads are per corner too.

    One results table, one ROW per corner, each saying which corner it was.
    Run it with run_ocean, then summarise_corners for the worst case.
    """
    for _corner, _files in (processes or {}).items():
        _reference_pdk(_files, f"the simulator reads these models at the {_corner} corner",
                       "pvt_script")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    table = f"{base}/{label}.txt"
    try:
        runs = expand_pvt(processes=processes, temps=temps,
                          variables=bench.supply_variables,
                          supply_tolerance=supply_tolerance,
                          supply_values=supply_values, max_runs=max_runs)
        for run in runs:
            run.fixed = bench.fixed_variables
        built, saves, supplies = _bench_measures(bench, measures, analyses)
        script = render_script(
            lib=bench.lib, cell=bench.cell, analyses=analyses, measures=built,
            runs=runs, results_dir=f"{base}/{label}", table_path=table,
            saves=saves, supplies=supplies,
            title=f"{bench.tier}-tier bench {bench.lib}/{bench.cell}, "
                  f"{len(runs)} PVT corners")
    except OceanError as exc:
        return f"[bad_input] {exc}"
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, built,
                       corners=[r.label for r in runs],
                       next=f"run_ocean({path!r}, confirm=true), poll check_sim_log "
                            f"(this is {len(runs)} simulations), then "
                            f"summarise_corners({table!r}, spec)")


@mcp.tool()
@guarded
def monte_carlo_script(bench_cell: str, analyses: dict, measures: list[dict],
                       iterations: int = 200, variation: str = "mismatch",
                       model_files: list[list[str]] | None = None,
                       temp: float | None = None, label: str = "mc") -> str:
    """Write the OCEAN for a Monte Carlo run of a bench.

    variation: "mismatch", "process" or "processAndMismatch". model_files:
    the designer's statistical model files and sections ([[path, section]]),
    which stay on their box. Measures as for testbench_script but scalar
    only: a settled transient read is per run and is refused here.

    Writes one ROW per iteration; an iteration that produced no value is
    status=error, never interpolated. OCEAN's Monte Carlo options vary
    between releases, so check the first run's log. Then
    summarise_monte_carlo for the distribution and the yield.
    """
    _reference_pdk(model_files, "the simulator reads these models and the Monte Carlo section", "monte_carlo_script")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    table = f"{base}/{label}.txt"
    try:
        built, saves, supplies = _bench_measures(bench, measures, analyses)
        script = render_monte_carlo(
            lib=bench.lib, cell=bench.cell, analyses=analyses, measures=built,
            iterations=iterations, variation=variation,
            results_dir=f"{base}/{label}", table_path=table,
            model_files=[tuple(m) for m in (model_files or [])], temp=temp,
            desvars=bench.supply_variables, fixed=bench.fixed_variables,
            saves=saves, supplies=supplies)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    path = f"{base}/{label}.ocn"
    return _put_script(script, path, table, built,
                       iterations=iterations, variation=variation,
                       next=f"run_ocean({path!r}, confirm=true), poll check_sim_log, "
                            f"then summarise_monte_carlo({table!r}, spec)")


@mcp.tool()
@guarded
def read_sim_table(path: str, spec: dict | None = None,
                   label: str | None = None, block: str | None = None) -> str:
    """Read a results table written by a generated OCEAN script, exactly.

    Each row is one run. A failed run says status=error and is never counted
    as passing; a measurement that raised reads as missing; a settling read
    whose waveform was still moving is withheld. With spec, every row is
    checked against it. With label, the first good row is stored for
    compare_measurements -- e.g. "confirm" against what a sweep predicted.
    With spec and block, the result is recorded in the ledger: "block_alone"
    for an ideal bench, "block_in_context" (check "nominal_real") for a real
    one.
    """
    read = SESSION.read_remote(path)
    table = parse_table(read.text)
    _learn(table, path)
    rows = []
    for row in table.rows:
        entry = row.as_dict()
        if spec and row.ok:
            entry["spec"] = check_spec(row.metrics, spec)
        rows.append(entry)
    good = [r for r in table.rows if r.ok]
    payload = {"path": path, "bench": table.bench, "complete": table.complete,
               "rows": rows, "problems": table.problems}
    if spec:
        failing = [r["run"] for r in rows if "spec" in r and not r["spec"]["pass"]]
        payload["headline"] = (
            "every completed run meets the spec" if good and not failing
            and not table.problems else
            f"{len(failing)} run(s) fail the spec" if failing else
            "nothing to judge: no run completed cleanly")
    if label and good:
        SESSION.measurements[label] = {k: v for k, v in good[0].metrics.items()
                                       if v is not None}
        payload["stored_as"] = label
    if spec and block:
        bench_tier = _bench_tier(table.bench)
        status = ("fail" if failing else
                  "pass" if good and not table.problems else "incomplete")
        recorded = _record_tier(
            block, "block_in_context" if bench_tier == "real" else "block_alone",
            "nominal_real" if bench_tier == "real" else (label or "nominal"),
            status, path, f"bench_tier={bench_tier}; {payload['headline']}")
        payload["recorded"] = recorded
    return _dump(payload)


def _bench_tier(bench: str) -> str:
    """The tier of a bench named in a table header, if this session planned it."""
    planned = SESSION.benches.get(bench.rsplit("/", 1)[-1])
    return planned.tier if planned is not None else "unknown"


@mcp.tool()
@guarded
def summarise_corners(path: str, spec: dict, block: str | None = None) -> str:
    """The worst case of each spec metric across the PVT corners of a table.

    spec: {"dc_gain_db": {"min": 50}, "power_w": {"max": 1e-4}}. For each
    metric: the worst value, the corner it came from, its margin, and every
    failing corner. A corner that did not complete makes the result not a
    pass, whatever the others say. Name the block to record it as the "pvt"
    check of its "block_in_context" tier (run on the real-tier bench).
    """
    table = parse_table(SESSION.read_remote(path).text)
    if table.kind == "mc":
        return ("[bad_input] this is a Monte Carlo table; use "
                "summarise_monte_carlo")
    _learn(table, path)
    try:
        payload = corner_summary(table, spec)
    except ValueError as exc:
        return f"[bad_input] {exc}"
    payload["path"] = path
    payload["bench"] = table.bench
    status = ("pass" if payload["pass"] else
              "fail" if any(m.get("status") == "fail"
                            for m in payload["metrics"].values()) else "incomplete")
    recorded = _record_tier(block, "block_in_context", "pvt", status, path,
                            f"bench_tier={_bench_tier(table.bench)}; "
                            f"{payload['headline']}")
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


@mcp.tool()
@guarded
def summarise_monte_carlo(path: str, spec: dict | None = None,
                          confidence: float = 0.95,
                          min_yield: float | None = None,
                          block: str | None = None) -> str:
    """Distribution, sigma to each limit, and yield of a Monte Carlo table.

    For each metric: mean, sample standard deviation, min, max and mean
    +/- 3 sigma; with spec, the sigmas to the nearest limit and the yield,
    per metric and jointly. The yield carries a one-sided Clopper-Pearson
    lower bound at the given confidence: 200 of 200 passing supports about
    98.5 % at 95 %, not 100 %. Quote the bound, not the raw fraction.

    min_yield is the designer's target (e.g. 0.99): the lower bound is judged
    against it. Name the block to record the result as the "monte_carlo"
    check of its "block_in_context" tier; without min_yield it stays open
    for the designer to judge.
    """
    table = parse_table(SESSION.read_remote(path).text)
    try:
        payload = mc_summary(table, spec or {}, confidence)
    except ValueError as exc:
        return f"[bad_input] {exc}"
    if table.kind != "mc":
        payload["warnings"].insert(0, "this table was not written by a Monte "
                                      "Carlo script; its rows are not samples")
    payload.update(path=path, bench=table.bench, **table.meta)
    joint = payload["joint"]
    if joint is None:
        status = "incomplete"
    elif min_yield is None:
        status = "open"
    else:
        status = "pass" if joint["yield_lower_bound"] >= min_yield else "fail"
        payload["min_yield"] = min_yield
        payload["meets_min_yield"] = status == "pass"
    if status == "pass" and payload["failed_iterations"]:
        status = "open"     # the failed iterations need explaining first
    recorded = _record_tier(block, "block_in_context", "monte_carlo", status,
                            path, f"bench_tier={_bench_tier(table.bench)}; "
                                  f"{payload['headline']}")
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


# -- corners across several machines ------------------------------------------
#: Refusals and stops pass straight through a probe or a launch: a host that
#: trips the PDK boundary or the stop flag is not a host that "did not answer".
_FARM_PASS = (StoppedByUser, RateLimited, PolicyViolation)


def _farm_inventory(names: list[str] | None = None):
    hosts, problems = farm_mod.load_hosts(SESSION.cfg.farm.hosts)
    if names:
        unknown = sorted(set(names) - {h.name for h in hosts})
        if unknown:
            raise farm_mod.FarmError(f"no host named {unknown}; farm_hosts lists them")
        hosts = [h for h in hosts if h.name in names]
    return hosts, problems


def _farm_probe(hosts) -> None:
    """Ask each host what it has, over its own route, and keep the answer."""
    if not hosts:
        return
    folder = f"{SESSION.cfg.remote.home}/sim/.farm"
    token = farm_mod.nonce()
    stem = f"{folder}/probe-{token[:10]}"
    SESSION.run_command(f"mkdir -p {remote_paths.sh_path(folder)}", confirm=True)
    SESSION.put_remote(f"{token}\n".encode(), f"{stem}.nonce")
    for host in hosts:
        ack, ack_path = farm_mod.nonce(), f"{stem}-{host.name}.ack"
        how = host.where()
        try:
            result, how = farm_mod.run_on(
                SESSION, host, farm_mod.probe_script(host, f"{stem}.nonce", ack_path, ack))
            text, ran = result.stdout, True
        except _FARM_PASS:
            raise
        except (VVError, OSError, subprocess.TimeoutExpired) as exc:
            text, ran = f"{type(exc).__name__}: {exc}", False
        ack_seen = False
        if ran and f"{farm_mod.MARK} wrote ok" in text:
            try:
                back = SESSION.read_remote(ack_path, max_bytes=200)
                ack_seen = back.data.decode("utf-8", "replace").strip() == ack
            except _FARM_PASS:
                raise
            except (VVError, OSError):
                ack_seen = False
        SESSION.farm_states[host.name] = farm_mod.parse_probe(
            host, text, ran=ran, nonce=token, ack_seen=ack_seen, how=how)


def _farm_licences(feature: str) -> tuple[int | None, dict]:
    """Free tokens of one feature, read from the licence server now."""
    command = SESSION.cfg.farm.licence_command or "lmstat -a"
    probe = SESSION.run_command(command, timeout_s=90.0)
    info: dict = {"command": command, "feature": feature}
    if probe.exit_code != 0 and not probe.stdout.strip():
        info["error"] = ("lmstat did not run. Set farm.licence_command to the "
                         "command the CAD team uses")
        return None, info
    found = licenses_mod.find(licenses_mod.parse_lmstat(probe.stdout), feature)
    if found is None or found.error:
        info["error"] = (found.error if found is not None else
                         f"the licence server reported no feature matching {feature!r}")
        return None, info
    info.update(feature=found.name, free=found.free, issued=found.issued,
                held_by=found.users[:6])
    return found.free, info


def _farm_plan(plan: str):
    found = SESSION.farm_plans.get(plan)
    if found is None:
        raise farm_mod.FarmError(
            f"no plan {plan!r} in this session; plans: {sorted(SESSION.farm_plans) or 'none'}")
    return found


@mcp.tool()
@guarded
def farm_hosts(probe: bool = False) -> str:
    """The machines corner runs may be split across, and which can be used.

    With probe=true each host is asked, over its own route, for the
    simulator on its PATH, its cores and load, and whether it shares the
    design server's simulation directory both ways: it must read a file
    written here, and a file it writes must be read back here. A host that
    fails any of these is listed with the reason and never planned onto.
    Without probe, the last answer is shown.
    """
    hosts, problems = _farm_inventory()
    if probe:
        _farm_probe(hosts)
    rows, slots = [], 0
    for host in hosts:
        state = SESSION.farm_states.get(host.name)
        if state is None or state.host != host:
            rows.append({**host.as_dict(), "where": host.where(), "probed": False})
            continue
        row = state.as_dict()
        row["probed_s_ago"] = round(time.time() - state.probed_at)
        rows.append(row)
        slots += state.slots if state.usable else 0
    farm = SESSION.cfg.farm
    payload = {
        "hosts": rows,
        "usable": sum(1 for r in rows if r.get("usable")),
        "slots": slots,
        "leave_free": farm.leave_free,
        "max_parallel": farm.max_parallel,
        "licence_feature": farm.licence_feature or "not set",
    }
    if problems:
        payload["config_problems"] = problems
    if not hosts:
        payload["note"] = ("no machines yet. farm_add_host adds one; the design "
                           "server itself is route='primary'")
    elif not probe:
        payload["note"] = "farm_hosts(probe=true) asks each machine again"
    return _dump(payload)


@mcp.tool()
@guarded
def farm_add_host(name: str, route: str = "via_primary", host: str = "",
                  user: str = "", port: int = 22, slots: int = 1,
                  workdir: str = "", ocean: str = "ocean", setup: str = "",
                  key_file: str = "", known_hosts: str = "",
                  trust_on_first_use: bool = False, confirm: bool = False) -> str:
    """Add (or replace) a machine that corner runs may be started on.

    route: "primary" is the design server itself; "via_primary" runs ssh on
    the design server to reach another machine, which needs nothing opened
    from outside; "ssh" connects from this computer. slots: runs at once on
    it, each holding a simulator licence. workdir: where its OCEAN starts,
    the directory whose cds.lib knows the bench's library (empty: where
    Virtuoso was started). ocean: the command or its full path. setup: an
    sh file sourced first, e.g. the site's module loads.

    Starting simulations on a machine is the designer's decision, so this
    needs confirm=true. Saved to the config; probe it with farm_hosts.
    """
    new = farm_mod.Host(
        name=name, route=route, host=host, user=user, port=int(port),
        key_file=key_file, known_hosts=known_hosts,
        trust_on_first_use=bool(trust_on_first_use), slots=int(slots),
        workdir=workdir, ocean=ocean, setup=setup)
    new.validate()
    if not confirm:
        raise PolicyViolation(
            f"adding {new.where()} lets simulations be started there; re-issue "
            "with confirm=true once the designer has said this machine may be used")
    kept = [h for h in SESSION.cfg.farm.hosts if h.get("name") != name]
    replaced = len(kept) != len(SESSION.cfg.farm.hosts)
    SESSION.cfg.farm.hosts = [*kept, new.as_dict()]
    SESSION.cfg.save()
    SESSION.farm_states.pop(name, None)
    SESSION.journal.record("farm_add_host", **new.as_dict())
    return _dump({"added": name, "replaced": replaced, "where": new.where(),
                  "next": "farm_hosts(probe=true)"})


@mcp.tool()
@guarded
def farm_remove_host(name: str) -> str:
    """Take a machine out of the inventory. Runs already started there go on.

    Removing only narrows where new plans may go, so it needs no
    confirmation. A plan made earlier keeps its own copy of the host, so its
    status and results can still be read.
    """
    kept = [h for h in SESSION.cfg.farm.hosts if h.get("name") != name]
    if len(kept) == len(SESSION.cfg.farm.hosts):
        return f"[not_found] no host named {name!r}"
    SESSION.cfg.farm.hosts = kept
    SESSION.cfg.save()
    SESSION.farm_states.pop(name, None)
    SESSION.journal.record("farm_remove_host", name=name)
    return _dump({"removed": name, "hosts": [h.get("name") for h in kept]})


def _farm_size(hosts: list[str] | None, licence_feature: str | None,
               free_licences: int | None):
    """Licences free now and the usable hosts, or the refusal to return.

    Shared by farm_plan and farm_monte_carlo, so both are sized the same
    way: from lmstat for the feature (or a count the designer states), and
    from hosts probed within the last few minutes.
    """
    farm = SESSION.cfg.farm
    feature = licence_feature or farm.licence_feature
    if free_licences is not None:
        free, licence = int(free_licences), {"free": int(free_licences)}
        source = "stated by the designer, not read from the licence server"
    elif not feature:
        return ("[bad_input] name the simulator licence feature (licence_feature, "
                "or farm.licence_feature in the config) so the plan is sized from "
                "what is free. Fanning out without looking is not done")
    else:
        free, licence = _farm_licences(feature)
        if free is None:
            return _dump({"planned": False, "licence": licence,
                          "reason": "the free licence count is unknown, so nothing "
                                    "is planned. Fix the lmstat command, or give "
                                    "free_licences if the designer knows it"})
        source = f"read now with {licence['command']}"

    chosen, problems = _farm_inventory(hosts)
    stale = [h for h in chosen
             if (s := SESSION.farm_states.get(h.name)) is None or s.host != h
             or time.time() - s.probed_at > farm_mod.PROBE_FRESH_S]
    _farm_probe(stale)
    states = [SESSION.farm_states[h.name] for h in chosen if h.name in SESSION.farm_states]
    usable = [s for s in states if s.usable]
    unusable = {s.host.name: s.problems or ["not usable"] for s in states if not s.usable}

    return feature, free, licence, source, usable, unusable, problems


@mcp.tool()
@guarded
def farm_plan(bench_cell: str, analyses: dict, measures: list[dict],
              processes: dict[str, list[list[str]]], temps: list[float],
              supply_tolerance: float | None = None,
              supply_values: dict[str, list[float]] | None = None,
              max_runs: int = 100, label: str = "pvt",
              licence_feature: str | None = None,
              free_licences: int | None = None, tokens_per_run: int = 1,
              hosts: list[str] | None = None) -> str:
    """Split a bench's PVT corners across the farm, sized by free licences.

    The corners are the same as pvt_script's (same arguments). How many run
    at once is the smallest of: the licences free now less farm.leave_free,
    divided by tokens_per_run; the usable hosts' slots; farm.max_parallel;
    and the number of corners. The licence count is read with lmstat for
    licence_feature (or farm.licence_feature); free_licences is only for a
    number the designer has given you when lmstat cannot be run, and the
    plan says it was stated, not measured. No licences to spare: refused.

    Each shard is one OCEAN script on one host, with its corners dealt
    round-robin so no shard gets all the slow ones; scripts go in one new
    directory under the bench's sim directory. Nothing starts here: show the
    plan, then farm_run.
    """
    for _corner, _files in (processes or {}).items():
        _reference_pdk(_files, f"the simulator reads these models at the {_corner} corner",
                       "farm_plan")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    if not re.match(r"^[A-Za-z0-9_.+-]+$", label):
        return "[bad_input] label must be one plain word"
    sized = _farm_size(hosts, licence_feature, free_licences)
    if isinstance(sized, str):
        return sized
    feature, free, licence, source, usable, unusable, problems = sized
    farm = SESSION.cfg.farm

    try:
        runs = expand_pvt(processes=processes, temps=temps,
                          variables=bench.supply_variables,
                          supply_tolerance=supply_tolerance,
                          supply_values=supply_values, max_runs=max_runs)
    except OceanError as exc:
        return f"[bad_input] {exc}"
    for run in runs:
        run.fixed = bench.fixed_variables
    budget = farm_mod.budget(
        free=free, leave_free=farm.leave_free,
        slots=sum(s.slots for s in usable), max_parallel=farm.max_parallel,
        runs=len(runs), tokens_per_run=tokens_per_run, source=source)
    budget.licence.update(licence)
    if budget.parallel < 1:
        return _dump({"planned": False, "corners": len(runs),
                      "budget": budget.as_dict(), "unusable_hosts": unusable,
                      "config_problems": problems})

    plan_id = secrets.token_hex(3)
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    try:
        built, saves, supplies = _bench_measures(bench, measures, analyses)
        pieces = farm_mod.split(runs, usable, budget.parallel, base=base,
                                label=label, plan_id=plan_id)
        scripts = [render_script(
            lib=bench.lib, cell=bench.cell, analyses=analyses, measures=built,
            runs=group, results_dir=shard.results_dir, table_path=shard.table,
            saves=saves, supplies=supplies,
            title=(f"{bench.tier}-tier bench {bench.lib}/{bench.cell}, shard "
                   f"{shard.index} of {len(pieces)} on {shard.host}, "
                   f"{len(group)} PVT corners")) for shard, group in pieces]
    except OceanError as exc:
        return f"[bad_input] {exc}"
    folder = f"{base}/{label}-{plan_id}"
    SESSION.run_command(f"mkdir -p {remote_paths.sh_path(folder)}", confirm=True)
    written = []
    for (shard, _group), script in zip(pieces, scripts):
        upload = SESSION.put_remote(script.encode("ascii"), shard.script)
        written.append({"shard": shard.index, "verified": bool(upload.get("verified", True)),
                        "over": upload.get("transport", "vnc")})
    plan = farm_mod.Plan(
        id=plan_id, label=label, bench=f"{bench.lib}/{bench.cell}", dir=folder,
        runs=[r.label for r in runs], shards=[s for s, _ in pieces], budget=budget,
        hosts={s.host.name: s.host for s in usable},
        stated=free_licences is not None, feature=feature or "",
        tokens_per_run=max(1, int(tokens_per_run)))
    SESSION.farm_plans[plan_id] = plan
    SESSION.journal.record("farm_plan", plan=plan_id, bench=plan.bench,
                           corners=len(runs), shards=len(pieces),
                           budget=budget.as_dict())
    payload = plan.as_dict()
    payload.update(written=written, measures=[m.as_dict() for m in built],
                   next=f"farm_run({plan_id!r}, confirm=true) starts "
                        f"{len(pieces)} simulator(s) at once")
    if unusable:
        payload["unusable_hosts"] = unusable
    if problems:
        payload["config_problems"] = problems
    return _dump(payload)


@mcp.tool()
@guarded
def farm_monte_carlo(bench_cell: str, analyses: dict, measures: list[dict],
                     iterations: int = 200, variation: str = "mismatch",
                     model_files: list[list[str]] | None = None,
                     temp: float | None = None, label: str = "mc",
                     licence_feature: str | None = None,
                     free_licences: int | None = None, tokens_per_run: int = 1,
                     hosts: list[str] | None = None) -> str:
    """Split one Monte Carlo run across the farm, by iteration block.

    The same run as monte_carlo_script (same arguments), divided into
    contiguous blocks of iterations, one per shard: shard k runs iterations
    first..first+n-1 of the same sampling sequence (OCEAN ?startIter), so the
    shards together are one run of `iterations`, never several runs that may
    repeat each other's samples. Sized like farm_plan: free licences less
    farm.leave_free, the usable hosts' slots, farm.max_parallel. Nothing
    starts here: show the plan, then farm_run; farm_collect merges the blocks,
    checks that no shard repeated another's samples, and summarises as
    summarise_monte_carlo does.
    """
    _reference_pdk(model_files, "the simulator reads these models and the Monte Carlo section",
                   "farm_monte_carlo")
    bench = SESSION.benches.get(bench_cell)
    if bench is None:
        return f"[not_found] no planned bench {bench_cell!r}"
    if not re.match(r"^[A-Za-z0-9_.+-]+$", label):
        return "[bad_input] label must be one plain word"
    if not 2 <= int(iterations) <= 10000:
        return "[bad_input] iterations must be between 2 and 10000"
    sized = _farm_size(hosts, licence_feature, free_licences)
    if isinstance(sized, str):
        return sized
    feature, free, licence, source, usable, unusable, problems = sized
    farm = SESSION.cfg.farm
    budget = farm_mod.budget(
        free=free, leave_free=farm.leave_free,
        slots=sum(s.slots for s in usable), max_parallel=farm.max_parallel,
        runs=int(iterations), tokens_per_run=tokens_per_run, source=source)
    budget.licence.update(licence)
    if budget.parallel < 1:
        return _dump({"planned": False, "iterations": int(iterations),
                      "budget": budget.as_dict(), "unusable_hosts": unusable,
                      "config_problems": problems})

    plan_id = secrets.token_hex(3)
    base = f"{SESSION.cfg.remote.home}/sim/{bench.cell}"
    try:
        built, saves, supplies = _bench_measures(bench, measures, analyses)
        shards = farm_mod.split_iterations(int(iterations), usable, budget.parallel,
                                           base=base, label=label, plan_id=plan_id)
        scripts = [render_monte_carlo(
            lib=bench.lib, cell=bench.cell, analyses=analyses, measures=built,
            iterations=len(shard.runs), start_iter=shard.first, variation=variation,
            results_dir=shard.results_dir, table_path=shard.table,
            model_files=[tuple(m) for m in (model_files or [])], temp=temp,
            desvars=bench.supply_variables, fixed=bench.fixed_variables,
            saves=saves, supplies=supplies) for shard in shards]
    except (OceanError, farm_mod.FarmError) as exc:
        return f"[bad_input] {exc}"
    folder = f"{base}/{label}-{plan_id}"
    SESSION.run_command(f"mkdir -p {remote_paths.sh_path(folder)}", confirm=True)
    written = []
    for shard, script in zip(shards, scripts):
        upload = SESSION.put_remote(script.encode("ascii"), shard.script)
        written.append({"shard": shard.index, "verified": bool(upload.get("verified", True)),
                        "over": upload.get("transport", "vnc")})
    plan = farm_mod.Plan(
        id=plan_id, label=label, bench=f"{bench.lib}/{bench.cell}", dir=folder,
        runs=[farm_mod.mc_label(k) for k in range(1, int(iterations) + 1)],
        shards=shards, budget=budget, hosts={s.host.name: s.host for s in usable},
        stated=free_licences is not None, feature=feature or "",
        tokens_per_run=max(1, int(tokens_per_run)), kind="mc", variation=variation)
    SESSION.farm_plans[plan_id] = plan
    SESSION.journal.record("farm_monte_carlo", plan=plan_id, bench=plan.bench,
                           iterations=int(iterations), variation=variation,
                           shards=len(shards), budget=budget.as_dict())
    payload = plan.as_dict()
    payload.update(written=written, measures=[m.as_dict() for m in built],
                   variation=variation,
                   next=f"farm_run({plan_id!r}, confirm=true) starts "
                        f"{len(shards)} simulator(s) at once")
    if unusable:
        payload["unusable_hosts"] = unusable
    if problems:
        payload["config_problems"] = problems
    return _dump(payload)


@mcp.tool()
@guarded
def farm_run(plan: str, confirm: bool = False, dry_run: bool = False) -> str:
    """Start a plan's shards, as many as the licences free right now allow.

    The licence server is read again first; shards that would queue are
    left pending rather than started, and calling this again later starts
    them. Each shard starts detached on its host with its own log, which
    ends with AG_OCEAN_DONE as a run_ocean log does. dry_run shows the exact
    command for each host and starts nothing. Needs confirm=true: these are
    simulator licences the rest of the team shares.
    """
    p = _farm_plan(plan)
    pending = p.pending()
    if not pending:
        return _dump({"launched": [], "note": "every shard has been started; "
                                              f"farm_status({plan!r})"})
    workdir_default = None
    commands = []
    for shard in pending:
        host = p.hosts[shard.host]
        workdir = host.workdir
        if not workdir:
            workdir_default = workdir_default or _virtuoso_workdir()
            workdir = workdir_default
        if not workdir:
            return (f"[bad_input] host {host.name!r} has no workdir and the "
                    "directory Virtuoso was started in could not be read. "
                    "farm_add_host again with workdir")
        script = farm_mod.launch_script(host, workdir=workdir, script=shard.script,
                                        log=shard.log)
        commands.append((shard, host, script))
    if dry_run or SESSION.guard.dry_run:
        return _dump({"dry_run": True, "would_start": [
            {"shard": s.index, "host": h.name, "where": h.where(),
             "command": farm_mod.wrap(h, script)} for s, h, script in commands]})
    if not confirm:
        raise PolicyViolation(
            f"this starts up to {len(pending)} simulator run(s) at once on "
            f"{', '.join(sorted({h.name for _, h, _ in commands}))}; re-issue with "
            "confirm=true once the designer has agreed")

    if p.stated:
        allowed, licence = len(pending), {"source": "stated by the designer at plan time"}
    else:
        free, licence = _farm_licences(p.feature)
        if free is None:
            return _dump({"launched": [], "licence": licence,
                          "reason": "the licence server could not be read, so "
                                    "nothing was started"})
        spare = max(0, free - SESSION.cfg.farm.leave_free)
        allowed = spare // p.tokens_per_run
    launched, failed = [], []
    for shard, host, script in commands[:allowed]:
        try:
            result, how = farm_mod.run_on(SESSION, host, script)
        except _FARM_PASS:
            raise
        except (VVError, OSError, subprocess.TimeoutExpired) as exc:
            failed.append({"shard": shard.index, "host": host.name,
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        if result.exit_code != 0:
            failed.append({"shard": shard.index, "host": host.name,
                           "error": result.stdout.strip()[:300] or f"exit {result.exit_code}"})
            continue
        shard.state, shard.launched_at = "launched", time.time()
        shard.command = farm_mod.wrap(host, script)
        launched.append({"shard": shard.index, "host": host.name, "over": how,
                         ("iterations" if p.kind == "mc" else "corners"): len(shard.runs),
                         "log": shard.log})
    SESSION.journal.record("farm_run", plan=plan, launched=launched, failed=failed,
                           licence=licence)
    held = [s.index for s in p.pending()]
    payload = {"launched": launched, "licence": licence}
    if failed:
        payload["failed_to_start"] = failed
    if held:
        payload["pending"] = held
        payload["note"] = (
            f"{len(held)} shard(s) held back"
            + (" because starting them now would take licences the team needs"
               if allowed < len(pending) else "")
            + f". Call farm_run({plan!r}, confirm=true) again once others finish")
    payload["next"] = f"farm_status({plan!r}) until every shard has finished"
    return _dump(payload)


@mcp.tool()
@guarded
def farm_status(plan: str) -> str:
    """How each shard of a plan is doing, read from its log.

    Each started shard's log is read and judged as check_sim_log does:
    finished, still running, or queued for a licence (not hung: do not kill
    it and do not start another). Shards not started yet are listed as
    pending.
    """
    p = _farm_plan(plan)
    shards, counts = [], {"finished": 0, "running": 0, "queued": 0, "pending": 0,
                          "unusable": 0}
    for shard in p.shards:
        entry = {"shard": shard.index, "host": shard.host,
                 ("iterations" if p.kind == "mc" else "corners"): len(shard.runs)}
        if shard.state != "launched":
            entry["state"] = "pending"
            counts["pending"] += 1
            shards.append(entry)
            continue
        try:
            read = SESSION.read_remote(shard.log)
        except _FARM_PASS:
            raise
        except (VVError, OSError) as exc:
            entry.update(state="no log yet", detail=str(exc)[:200])
            counts["running"] += 1
            shards.append(entry)
            continue
        health = check_run_log(read.text)
        entry.update(read_over=read.transport, verdict=health.verdict)
        if health.finished:
            entry["state"] = "finished" if health.usable else "finished with problems"
            counts["finished" if health.usable else "unusable"] += 1
        elif health.waiting_for_licence:
            entry["state"] = "queued for a licence"
            counts["queued"] += 1
        else:
            entry["state"] = "running"
            counts["running"] += 1
        if health.findings and not health.usable:
            entry["findings"] = [f.as_dict() for f in health.findings[:3]]
        shards.append(entry)
    done = counts["finished"] + counts["unusable"]
    payload = {"plan": plan, "bench": p.bench, "counts": counts, "shards": shards}
    if counts["pending"] and done:
        payload["next"] = f"farm_run({plan!r}, confirm=true) starts the pending shards"
    elif done == len(p.shards):
        payload["next"] = f"farm_collect({plan!r}, spec)"
    return _dump(payload)


@mcp.tool()
@guarded
def farm_collect(plan: str, spec: dict, block: str | None = None,
                 confidence: float = 0.95, min_yield: float | None = None) -> str:
    """Merge a plan's shards: the worst corner, or the Monte Carlo yield.

    Reads every shard's results table and merges them; every row carries the
    host that ran it and the channel its table was read over. A corner plan
    (farm_plan) is summarised as summarise_corners does: a planned corner
    with no result is status=missing and makes the result not a pass; with
    block, it is the "pvt" check of "block_in_context". A Monte Carlo plan
    (farm_monte_carlo) is summarised as summarise_monte_carlo does, with
    confidence and min_yield as there; first it checks that no shard
    repeated another's samples, and if one did, no yield is quoted. With
    block, it is the "monte_carlo" check of "block_in_context".
    """
    p = _farm_plan(plan)
    tables, read_over = {}, {}
    for shard in p.shards:
        if shard.state != "launched":
            continue
        try:
            read = SESSION.read_remote(shard.table)
        except _FARM_PASS:
            raise
        except (VVError, OSError):
            continue
        tables[shard.index] = parse_table(read.text)
        read_over[shard.index] = read.transport
    merged = farm_mod.collate(p, tables, read_over)
    if p.kind == "mc":
        return _farm_collect_mc(p, merged, spec, block, confidence, min_yield)
    _learn(merged, f"farm:{plan}", bench=p.bench)
    try:
        payload = corner_summary(merged, spec)
    except ValueError as exc:
        return f"[bad_input] {exc}"
    payload.update(plan=plan, bench=p.bench, dir=p.dir,
                   per_host=farm_mod.per_host(merged),
                   hosts={name: host.where() for name, host in p.hosts.items()})
    status = ("pass" if payload["pass"] else
              "fail" if any(m.get("status") == "fail"
                            for m in payload["metrics"].values()) else "incomplete")
    recorded = _record_tier(block, "block_in_context", "pvt", status, p.dir,
                            f"bench_tier={_bench_tier(p.bench)}; split across "
                            f"{len(p.hosts)} host(s); {payload['headline']}")
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


def _farm_collect_mc(p, merged, spec: dict, block: str | None,
                     confidence: float, min_yield: float | None) -> str:
    duplicated = farm_mod.duplicated_samples(p, merged)
    merged.kind = "mc"
    try:
        payload = mc_summary(merged, spec or {}, confidence)
    except ValueError as exc:
        return f"[bad_input] {exc}"
    payload.update(plan=p.id, bench=p.bench, dir=p.dir, variation=p.variation,
                   per_host=farm_mod.per_host(merged),
                   hosts={name: host.where() for name, host in p.hosts.items()},
                   blocks={str(s.index): {"host": s.host, "iterations":
                           f"{s.first}..{s.first + len(s.runs) - 1}"} for s in p.shards})
    if duplicated:
        payload["duplicated_samples"] = duplicated
        payload["joint"] = None
        for entry in payload["metrics"].values():
            for key in ("yield", "yield_lower_bound", "pass", "fail"):
                entry.pop(key, None)
        payload["headline"] = ("not quoted: shards repeated each other's samples, so "
                               "the iterations are not independent. Run it on one "
                               "machine, or check how this release honours ?startIter")
        status = "incomplete"
    else:
        joint = payload["joint"]
        missing = [r.run for r in merged.rows if r.status == "missing"]
        if joint is None or missing:
            status = "incomplete"
        elif min_yield is None:
            status = "open"
        else:
            status = "pass" if joint["yield_lower_bound"] >= min_yield else "fail"
            payload["min_yield"] = min_yield
            payload["meets_min_yield"] = status == "pass"
        if status == "pass" and payload["failed_iterations"]:
            status = "open"
    recorded = _record_tier(block, "block_in_context", "monte_carlo", status, p.dir,
                            f"bench_tier={_bench_tier(p.bench)}; split across "
                            f"{len(p.hosts)} host(s); {payload['headline']}")
    if recorded:
        payload["recorded"] = recorded
    payload["status"] = status
    return _dump(payload)


@mcp.tool()
@guarded
def verification_status(block: str | None = None) -> str:
    """How far each block is verified, tier by tier, and what to run next.

    Tiers, cheapest first: checks, operating_point, block_alone,
    block_in_context (PVT and Monte Carlo on the real-tier bench),
    integration. A block is verified up to the highest tier with every tier
    below it cleared. A result above an uncleared tier is flagged: it stands
    on nothing checked. Results come from the tools given block=..., or from
    the designer through record_tier; the record is the session journal.
    """
    results = ledger.results_from_journal(SESSION.journal)
    if block:
        return _dump(ledger.block_status(results, block))
    blocks = ledger.all_blocks(results)
    if not blocks:
        return _dump({"blocks": [], "note": "nothing recorded yet: pass block=... "
                      "to review_schematic, check_operating_point, read_sim_table, "
                      "summarise_corners or summarise_monte_carlo"})
    return _dump({"blocks": [
        {k: v for k, v in ledger.block_status(results, b).items() if k != "tiers"}
        for b in blocks]})


@mcp.tool()
@guarded
def record_tier(block: str, tier: str, check: str, status: str, reason: str,
                evidence: str = "") -> str:
    """Record the designer's own statement about a check, with their reason.

    For two things only: accepting an open finding as deliberate
    (status "accepted"), and a check the designer ran by hand outside this
    tool ("pass" or "fail", with evidence saying where). Record only what the
    designer has told you, in their words; never your own judgement. It is
    marked as the designer's in the ledger and the audit report.
    """
    if status not in ledger.DESIGNER_STATUSES:
        return f"[bad_input] status must be one of {ledger.DESIGNER_STATUSES}"
    if not reason.strip():
        return "[bad_input] give the designer's reason; it goes in the audit record"
    try:
        result = ledger.make_result(block, tier, check, status, evidence=evidence,
                                    detail=reason.strip(), source="designer")
    except ledger.TierError as exc:
        return f"[bad_input] {exc}"
    ledger.record(SESSION.journal, result)
    return _dump({"recorded": result.as_dict(), "block": result.block,
                  "tier": tier, "see": "verification_status"})


@mcp.tool()
@guarded
def compare_to_model(model: dict, path: str | None = None,
                     label: str | None = None, run: str | None = None,
                     system: str | None = None,
                     blocks: list[str] | None = None) -> str:
    """Integration: the assembled system's numbers against its system model.

    model: {metric: {"expected": x, "tolerance": abs}} or "tolerance_pct";
    the numbers come from the designer's own system model (their behavioural
    model or budget) and none is assumed. The measured numbers come from a
    results table (path, optionally the run label) or a stored measurement
    set (label). Name the system to record its "integration" tier, and its
    blocks so a difference can be located: blocks not yet verified in
    context are the first suspects; if all are, the interfaces are.
    """
    if (path is None) == (label is None):
        return "[bad_input] give the results table (path) or a stored label, one of them"
    if path is not None:
        table = parse_table(SESSION.read_remote(path).text)
        rows = [r for r in table.rows if r.ok and (run is None or r.run == run)]
        if not rows:
            return (f"[not_found] no completed run{' ' + run if run else ''} in "
                    f"{path}; {'; '.join(table.problems) or 'check the log'}")
        measured, evidence = rows[0].metrics, f"{path}:{rows[0].run}"
    else:
        if label not in SESSION.measurements:
            return f"[not_found] no stored measurements {label!r}"
        measured, evidence = SESSION.measurements[label], f"measurements:{label}"
    try:
        payload = ledger.compare_to_model(measured, model)
    except ledger.TierError as exc:
        return f"[bad_input] {exc}"
    results = ledger.results_from_journal(SESSION.journal)
    statuses = {b: ledger.block_status(results, b) for b in (blocks or [])}
    payload["evidence"] = evidence
    payload["blocks"] = {b: st["verified_up_to"] for b, st in statuses.items()}
    unverified = [b for b, st in statuses.items()
                  if st["verified_up_to"] not in ("block_in_context", "integration")]
    if unverified:
        payload["warning"] = (
            f"{', '.join(unverified)} not verified in context: an integration "
            "pass over them is luck, and a failure cannot be located")
    payload["locate"] = ledger.locate(payload["outside"], statuses)
    recorded = _record_tier(system, "integration", "system_model",
                            payload["status"], evidence,
                            f"blocks={','.join(blocks or [])}")
    if recorded:
        payload["recorded"] = recorded
    return _dump(payload)


@mcp.tool()
@guarded
def audit_report() -> str:
    """What this session did, why, and on what evidence.

    Each decision with its reason, numbers attributed to the file they came
    from, and a digest over the whole record. Show this to the designer
    rather than a transcript.
    """
    report = build_audit(SESSION.journal)
    payload = report.as_dict()
    payload["markdown"] = report.summary()
    return _dump(payload)


@mcp.tool()
@guarded
def audit_export(directory: str = "~/.bifrost/audit") -> str:
    """Write the session record, its data and a replayable SKILL script.

    The replay script is the same changes as plain SKILL, one call per line,
    with each parameter's previous value in a comment -- so the work can be
    reviewed, reproduced, or undone by someone without this tool.
    """
    return _dump(write_audit(build_audit(SESSION.journal), directory))
