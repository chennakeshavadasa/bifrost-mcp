"""Generate docs/tools.md and docs/configuration.md from the code itself.

    python3 docs/make_reference.py

A hand-written reference for 106 tools and seventy-odd settings is a
reference that is wrong within a week. These are read out of the live MCP
registry and the config dataclasses, so they cannot describe something that
is not there, and `tests/test_docs.py` fails the build if they are stale.

Grouping follows the section comments in server.py, which is where the
author's own sense of what belongs together already lives.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server" / "src"))

from bifrost_mcp import config as config_mod  # noqa: E402
from bifrost_mcp import server as server_mod  # noqa: E402

# Section comments are written two ways in server.py: dashes on the
# left only, and dashes on both sides. Capturing the trailing dashes
# into the title silently dropped four sections and 24 tools.
SECTION = re.compile(r"^# -+ *(.+?) *-*$", re.M)
TOOLDEF = re.compile(r"^(?:async )?def (\w+)\(", re.M)

SECTION_TITLES = {
    "session": "Session and status",
    "screen + input": "Screen and input",
    "calibration": "Calibration",
    "terminal": "The terminal and uploads",
    "SKILL": "SKILL",
    "high-level verbs": "Reading and editing a design",
    "policy": "Policy, transports and safety",
    "circuit understanding": "Understanding a circuit",
    "transactional edits": "Transactional edits",
    "simulation": "Simulation and measurement",
    "the remote shell": "The remote shell",
    "hierarchy, layout, symbol": "Hierarchy, layout and symbols",
    "machine profiles": "Machine profiles",
    "design-down / verify-up: the flow": "The design flow",
    "testbenches (H2)": "Testbenches",
    "physical verification": "Physical verification: DRC and LVS",
    "Maestro (ADE Assembler)": "Maestro",
    "the optimiser": "The optimiser",
    "gm/ID": "gm/ID characterisation and sizing",
    "audit": "The audit record",
}


def sections_of(source: str) -> list[tuple[str, int]]:
    return [(m.group(1), m.start()) for m in SECTION.finditer(source)]


def section_for(source: str, name: str, marks: list[tuple[str, int]]) -> str:
    m = re.search(rf"^(?:async )?def {name}\(", source, re.M)
    if not m:
        return "Other"
    title = "Other"
    for label, at in marks:
        if at < m.start():
            title = SECTION_TITLES.get(label, label.capitalize())
        else:
            break
    return title


def clean(description: str) -> str:
    """Normalise a docstring so this file does not depend on the interpreter.

    CPython 3.13 dedents docstrings when it stores them; 3.12 and earlier
    keep the source indentation. Emitting the raw text therefore produced a
    different file on different Python versions, and the staleness check
    failed on three of four CI interpreters for a reason that had nothing to
    do with staleness. inspect.cleandoc gives the same text everywhere.
    """
    return inspect.cleandoc(description or "")


def one_line(description: str) -> str:
    first = clean(description).split("\n")[0].strip()
    return first or "_no description_"


def rest_of(description: str) -> str:
    parts = clean(description).split("\n", 1)
    return parts[1].strip() if len(parts) > 1 else ""


def signature(tool) -> str:
    """Render a tool's signature from the Python function, not the schema.

    The JSON schema is produced by whichever version of the MCP library
    resolves for the running interpreter, and it does not render unions the
    same way on every one. Generating from it made this file's contents
    depend on the Python version, so the staleness check failed on three of
    the four CI interpreters for a reason that had nothing to do with
    staleness. The function signature is the same text everywhere.
    """
    fn = getattr(server_mod, tool.name, None)
    fn = getattr(fn, "__wrapped__", fn)
    if fn is None:
        return f"{tool.name}(...)"
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return f"{tool.name}(...)"

    bits = []
    for name, param in params.items():
        optional = param.default is not inspect.Parameter.empty
        kind = param.annotation
        if kind is inspect.Parameter.empty:
            kind = ""
        else:
            # `from __future__ import annotations` keeps these as source text,
            # which is exactly what we want to print.
            kind = str(kind).replace("'", "")
        if "Context" in kind:
            continue                   # FastMCP fills it in; never an argument
        bits.append(f"{name}?" if optional else name)
        if kind:
            bits[-1] += f": {kind}"
    return f"{tool.name}({', '.join(bits)})"


def write_tools() -> int:
    tools = asyncio.run(server_mod.mcp.list_tools())
    source = (ROOT / "server/src/bifrost_mcp/server.py").read_text()
    marks = sections_of(source)

    grouped: dict[str, list] = {}
    for tool in tools:
        grouped.setdefault(section_for(source, tool.name, marks), []).append(tool)

    # Known order first, then anything the source grew that is not mapped --
    # dropping a group because nobody updated a dict is how 24 tools went
    # missing from this file the first time it was generated.
    order = list(SECTION_TITLES.values())
    order += [t for t in sorted(grouped) if t not in order]
    out = [
        "# Tool reference",
        "",
        f"All {len(tools)} tools the MCP server registers, grouped as they are "
        "grouped in the source.",
        "",
        "Generated by `docs/make_reference.py` from the live registry. Do not "
        "edit by hand: `tests/test_docs.py` regenerates it and fails if this "
        "file has drifted.",
        "",
        "A `?` marks an optional argument. Anything that changes design data "
        "also takes `confirm`, and refuses without it.",
        "",
    ]
    for title in order:
        if title not in grouped:
            continue
        out += [f"## {title}", ""]
        for tool in sorted(grouped[title], key=lambda t: t.name):
            out.append(f"### `{signature(tool)}`")
            out.append("")
            out.append(one_line(tool.description))
            body = rest_of(tool.description)
            if body:
                out += ["", "> " + body.replace("\n\n", "\n>\n").replace("\n", "\n> ")]
            out.append("")
    (ROOT / "docs/tools.md").write_text("\n".join(out).rstrip() + "\n")
    return len(tools)


def dataclass_rows(cls) -> list[tuple[str, str, str]]:
    """Each field of a config dataclass: its name, its default, its comment."""
    rows = []
    # Only this class's own lines: several classes share field names
    # (retries, timeout_s, enabled), and searching the whole module gave
    # each of them the first class's comment.
    source = [line.rstrip("\n") for line in inspect.getsourcelines(cls)[0]]
    for field in dataclasses.fields(cls):
        default = field.default
        if default is dataclasses.MISSING:
            default = "(list)" if field.default_factory is not dataclasses.MISSING \
                else "(required)"
        comment = ""
        for i, line in enumerate(source):
            if re.match(rf"\s*{field.name}\s*[:=]", line):
                notes = []
                j = i - 1
                while j >= 0 and source[j].strip().startswith("#:"):
                    notes.insert(0, source[j].strip()[2:].strip())
                    j -= 1
                comment = " ".join(notes)
                break
        rows.append((field.name, repr(default), comment))
    return rows


def describe_dataclass(cls) -> list[str]:
    return [f"| `{name}` | `{default}` | {comment} |"
            for name, default, comment in dataclass_rows(cls)]


def write_configuration() -> int:
    groups = [
        ("connection", config_mod.ConnectionCfg, "Where the VNC server is."),
        ("typing", config_mod.TypingCfg,
         "How keystrokes are paced. Raise the delays on a slow link."),
        ("upload", config_mod.UploadCfg, "Typed file uploads."),
        ("pixel_channel", config_mod.PixelChannelCfg,
         "The exact read channel: geometry learned by calibration."),
        ("safety", config_mod.SafetyCfg,
         "The rails. Narrow these, never widen them casually."),
        ("pdk", config_mod.PdkCfg,
         "Where the foundry kit lives, so its contents are never read."),
        ("ssh", config_mod.SshCfg, "The fast transport, when a site allows it."),
        ("sharedfs", config_mod.SharedFsCfg,
         "A directory both machines mount: the fast channel that needs no "
         "permission."),
        ("clipboard", config_mod.ClipboardCfg,
         "RFB server cut text as a read channel."),
        ("farm", config_mod.FarmCfg,
         "Machines a corner grid may be split across, and the licence rule."),
        ("mirror", config_mod.MirrorCfg,
         "The schematic mirror: each schematic read, kept on the laptop and "
         "checked against Virtuoso."),
        ("transactions", config_mod.TransactionsCfg,
         "Edits that land together or not at all, committed in one call "
         "where agent.il can."),
        ("remote", config_mod.RemoteCfg, "Paths on the EDA machine."),
        ("ocr", config_mod.OcrCfg, "The indicative-only fallback read."),
    ]
    out = [
        "# Configuration",
        "",
        "Every setting, read out of the dataclasses that define them.",
        "",
        "Generated by `docs/make_reference.py`. Do not edit by hand.",
        "",
        "The file lives at `~/.bifrost-mcp/config.json` unless "
        "`BIFROST_CONFIG` says otherwise, and is written whenever calibration or a "
        "setting changes. Nothing in it is secret: no password is accepted or "
        "stored anywhere in this tool.",
        "",
    ]
    total = 0
    for name, cls, blurb in groups:
        out += [f"## `{name}`", "", blurb, "",
                "| setting | default | what it is |", "|---|---|---|"]
        rows = describe_dataclass(cls)
        total += len(rows)
        out += rows + [""]
    (ROOT / "docs/configuration.md").write_text("\n".join(out).rstrip() + "\n")
    return total


if __name__ == "__main__":
    n_tools = write_tools()
    n_settings = write_configuration()
    print(f"docs/tools.md: {n_tools} tools")
    print(f"docs/configuration.md: {n_settings} settings")
