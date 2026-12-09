"""Write the reference page of the Bifrost website from the code itself.

    python3 docs/make_web.py <portfolio>/src/pages/bifrost/reference.md
    python3 docs/make_web.py --check <portfolio>/dist/bifrost   # after the build

The website (nithinpuru.com/bifrost/reference/) lists every tool and every
setting. Like docs/tools.md, it is read out of the live MCP registry and the
config dataclasses, so it cannot describe something that is not there.

Two differences from docs/tools.md, both because the page is public:

- Tools are grouped by task from an explicit map rather than by the section
  comments in server.py. A tool missing from the map stops the export: a new
  tool must be placed by someone, never dropped.
- The text is checked before it is written. The page is published, and the
  owner works under a PDK non-disclosure agreement, so a foundry, process or
  device name in a docstring must never reach it. A match stops the export
  and names the tool; fix the docstring, not this list. `--check` runs the
  same test over every built page of the site, the hand-written ones too.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server" / "src"))
sys.path.insert(0, str(ROOT / "docs"))

from bifrost_mcp import __version__
from bifrost_mcp import server as server_mod
from make_reference import clean, dataclass_rows, signature

GROUPS: list[tuple[str, str, list[str]]] = [
    (
        "Session and status",
        "Where things stand, and the stop.",
        ["status", "resume", "stop", "journal_tail"],
    ),
    (
        "Connection and screen",
        "The VNC session, keys and clicks, and blocking dialogs.",
        [
            "vnc_connect",
            "vnc_disconnect",
            "vnc_reconnect",
            "vnc_screenshot",
            "vnc_click",
            "vnc_key",
            "vnc_type",
            "list_dialogs",
            "close_dialog",
        ],
    ),
    (
        "Calibration and machine profiles",
        "Where the terminal and the CIW are, and saving a whole setup per machine.",
        [
            "set_point",
            "set_region",
            "list_calibration",
            "locate_pixel_window",
            "calibrate_pixel_channel",
            "profile_save",
            "profile_use",
            "profile_list",
            "profile_delete",
        ],
    ),
    (
        "Terminal, uploads and SKILL",
        "Preparing the shell, typing files onto the server, and running SKILL.",
        [
            "terminal_prepare",
            "terminal_run",
            "terminal_upload",
            "read_remote_file",
            "skill_bootstrap",
            "load_skill",
            "verify_ciw",
            "skill_run",
            "skill_batch",
            "skill_page",
            "read_output",
            "virtuoso_version",
        ],
    ),
    (
        "SKILL documentation",
        "The SKILL Finder and the reference pages installed with this Virtuoso, searched on the server.",
        [
            "skill_doc_info",
            "skill_find",
            "skill_doc",
            "skill_doc_search",
        ],
    ),
    (
        "SKILL compatibility",
        "Checking agent.il against the running release, and the record that gates what will not work there.",
        [
            "skill_selftest",
            "skill_compat",
        ],
    ),
    (
        "Channels",
        "Measuring which channels a site allows, and choosing one.",
        ["probe_transports", "transport_status", "pin_transport", "configure_ssh", "skill_relay",
         "tcp_relay"],
    ),
    (
        "Safety and the PDK boundary",
        "The rails: what may be written, and what is never read.",
        ["set_write_libs", "set_dry_run", "declare_pdk", "pdk_report"],
    ),
    (
        "Reading a design",
        "Libraries, cells, schematics, hierarchy, layout and symbols.",
        [
            "list_libs",
            "list_cells",
            "list_views",
            "get_schematic",
            "get_instance",
            "get_hierarchy",
            "get_layout",
            "get_symbol",
            "get_cell_properties",
            "cat_file",
        ],
    ),
    (
        "Understanding a circuit",
        "Recognition and review, computed from the netlist.",
        ["analyse_circuit", "review_schematic"],
    ),
    (
        "Editing a design",
        "Copies into the scratch library, single writes, transactions, and new schematics from a manifest.",
        [
            "copy_cell",
            "set_param",
            "check_schematic",
            "check_and_save",
            "tx_begin",
            "tx_stage",
            "tx_diff",
            "tx_commit",
            "tx_revert",
            "tx_list",
            "build_schematic",
            "manifest_from_schematic",
        ],
    ),
    (
        "Topology and sizing",
        "Ranked options, sizing proposals and sweeps.",
        ["topology_options", "choose_topology", "propose_sizing", "plan_sweep", "pareto_rank"],
    ),
    (
        "gm/ID characterisation",
        "Tables measured on the designer's own models, and sizing from them.",
        ["gmid_characterise", "load_gmid_table", "gmid_explore", "gmid_size"],
    ),
    (
        "Testbenches and simulation",
        "Benches from pin roles, runs, run health, measurements and the operating point.",
        [
            "plan_testbench",
            "build_testbench",
            "testbench_script",
            "rejection_script",
            "summarise_rejection",
            "run_ocean",
            "check_sim_log",
            "read_sim_table",
            "measure_ac",
            "psf_summary",
            "compare_measurements",
            "check_operating_point",
        ],
    ),
    (
        "Corners, Monte Carlo and licences",
        "PVT grids, statistics, and the licence server.",
        [
            "pvt_script",
            "summarise_corners",
            "monte_carlo_script",
            "summarise_monte_carlo",
            "license_status",
        ],
    ),
    (
        "Corners across several machines",
        "A corner grid, or one Monte Carlo run, split across the machines of a farm, sized by the licences free now.",
        [
            "farm_hosts",
            "farm_add_host",
            "farm_remove_host",
            "farm_plan",
            "farm_monte_carlo",
            "farm_run",
            "farm_status",
            "farm_collect",
        ],
    ),
    (
        "Maestro",
        "Reading and running the designer's own ADE Assembler setup.",
        ["maestro_read", "maestro_run", "maestro_results"],
    ),
    (
        "DRC and LVS",
        "Calibre with the designer's rule deck, through the remote shell.",
        ["drc_run", "read_drc", "lvs_run", "read_lvs"],
    ),
    (
        "Verification ledger and sign-off",
        "How far each block is verified.",
        ["verification_status", "record_tier", "compare_to_model"],
    ),
    (
        "Optimiser",
        "Final tuning of a verified block, ending in a proposal.",
        ["optimise_start", "optimise_step", "optimise_status"],
    ),
    (
        "Learning the circuit",
        "A model of every simulation read, sizing by Bayesian optimisation, rare failure rates by importance sampling, and the transfer function as formulas, each labelled for what it is.",
        [
            "surrogate_learn",
            "surrogate_fit",
            "surrogate_predict",
            "bo_start",
            "bo_step",
            "bo_status",
            "high_sigma_start",
            "high_sigma_step",
            "high_sigma_status",
            "small_signal",
        ],
    ),
    (
        "Missions",
        "A whole sizing job or high-sigma estimate handed over in one call: the server runs its rounds in the background, stops at checkpoints to ask, and ends in a proposal or an estimate.",
        ["mission_start", "high_sigma_mission", "mission_status", "mission_continue",
         "mission_stop"],
    ),
    (
        "Regression and node migration",
        "Baselines, what moved since, an overnight run that reports only regressions, and porting with the company's own script.",
        [
            "save_baseline",
            "check_regression",
            "list_baselines",
            "run_regressions",
            "register_migration_hook",
            "list_migration_hooks",
            "migrate_cell",
        ],
    ),
    (
        "Remote shell and SOS",
        "Shell commands on the server, and SOS check-in and check-out.",
        ["shell_run", "shell_capture", "sos_status", "sos_checkout", "sos_checkin"],
    ),
    ("Audit", "The record of the session, and a replay script.", ["audit_report", "audit_export"]),
]

SETTINGS = [
    ("connection", "ConnectionCfg", "Where the VNC server is, and how hard to retry."),
    ("typing", "TypingCfg", "How keystrokes are paced. Raise the delays on a slow link."),
    ("upload", "UploadCfg", "Typed file uploads, learned per link."),
    (
        "pixel_channel",
        "PixelChannelCfg",
        "The exact read channel; geometry is learned by calibration.",
    ),
    ("safety", "SafetyCfg", "The rails. Narrow these; never widen them casually."),
    ("pdk", "PdkCfg", "Where the PDK lives, so its contents are never read back."),
    ("ssh", "SshCfg", "The SSH channel, where a site allows it."),
    ("sharedfs", "SharedFsCfg", "A directory both machines mount."),
    ("farm", "FarmCfg", "Machines a corner grid may be split across, and the licence rule."),
    ("mirror", "MirrorCfg", "The schematic mirror: each schematic read, kept and checked."),
    ("transactions", "TransactionsCfg", "Edits that land together or not at all, in one call."),
    ("clipboard", "ClipboardCfg", "The VNC server's cut text as a read channel."),
    ("remote", "RemoteCfg", "Paths and windows on the design server."),
    ("ocr", "OcrCfg", "The labelled, indicative-only fallback read."),
]

#: Never published: a process node or any length written in nanometres (which
#: would name one), and the long dashes the owner's documents never use. The
#: patterns are generic on purpose, so this file names no particular process.
#: `30nA`, `1.5e-07` and a time of `1e-9` are ordinary and pass.
FORBIDDEN = re.compile(
    r"\b\d+(?:\.\d+)? ?nm\b|\b\d+(?:\.\d+)?n\b|"
    r"\b(?:l|length|min_length|lmin)\s*=\s*\d(?:\.\d+)?e-0?[89]\b|"
    r"\u2014|\u2013",
    re.IGNORECASE,
)

#: Company names and foundry device-name prefixes the owner has asked never to
#: appear on the site, kept as truncated SHA-256 digests so that this file,
#: which is published, does not name them either. Every word of the page
#: (split at anything but a letter or digit) is hashed and compared.
FORBIDDEN_WORDS = {
    "bbdefa2950f49882",
    "cf07b13b217bd48a",
    "ef31a17cd31ff1fd",
    "cfb12585da56e4c0",
    "87e1ed6b7b657e6e",
    "33a4f92544c328b3",
    "17b7a45dc3a95bfd",
    "47679f81beb4cebd",
    "968e2d5b08687bf4",
    "96eebba49dbbf422",
    "6be0d417d847e05c",
    "750c78dd3a47bfae",
}


def forbidden(text: str) -> list[str]:
    """Everything in `text` that must not be published, sorted."""
    found = {m.group(0) for m in FORBIDDEN.finditer(text)}
    for word in set(re.findall(r"[a-z0-9]+", text.lower())):
        if hashlib.sha256(word.encode()).hexdigest()[:16] in FORBIDDEN_WORDS:
            found.add(word)
    return sorted(found)


def slug(text: str) -> str:
    """The id Astro gives a heading (github-slugger, for ASCII headings)."""
    return re.sub(r"[^a-z0-9 _-]", "", text.lower()).replace(" ", "-")


def inline_html(text: str) -> str:
    """One run of docstring prose as HTML: `code`, **strong** and *em*.

    The site's markdown would curl the straight quotes in examples such as
    {"dc": {"saveOppoint": true}}, which then fail when copied, and would
    turn ` -- ` into a typographic dash the owner's documents never use. So
    the docstrings are written out as HTML, which the markdown leaves alone,
    and ` -- ` becomes ` - `.
    """
    text = re.sub(r"``([^`]+)``", r"`\1`", text)  # reST literals in config comments
    parts = re.split(r"(`[^`]*`)", text)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(f"<code>{html.escape(part[1:-1], quote=False)}</code>")
            continue
        part = html.escape(part.replace(" --\n", " -\n").replace(" -- ", " - "), quote=False)
        part = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", part)
        part = re.sub(r"(?<![*\w])\*([^*\s][^*]*)\*(?![*\w])", r"<em>\1</em>", part)
        out.append(part)
    return "".join(out)


def doc_html(description: str) -> str:
    """A docstring as one HTML block with no blank line inside it.

    Paragraphs become <p>, the first one the lead; lines indented under a
    paragraph are examples and become <pre>. The words are the tool's own.
    """
    blocks = []
    for para in re.split(r"\n\s*\n", clean(description).strip()):
        # Runs of prose lines and of indented example lines, in order.
        runs: list[tuple[bool, list[str]]] = []
        for line in para.split("\n"):
            is_example = line.startswith("  ") and bool(runs)
            if not runs or runs[-1][0] != is_example:
                runs.append((is_example, []))
            runs[-1][1].append(line[2:] if is_example else line.strip())
        for is_example, lines in runs:
            if is_example:
                code = html.escape("\n".join(lines), quote=False)
                blocks.append(f'<pre class="bf-doc__ex"><code>{code}</code></pre>')
            else:
                cls = "" if blocks else ' class="bf-doc__lead"'
                blocks.append(f"<p{cls}>{inline_html(' '.join(lines))}</p>")
    return '<div class="bf-doc">' + "".join(blocks) + "</div>"


def wrapped_signature(tool) -> str:
    """The signature, one argument per line when it would not fit."""
    text = signature(tool)
    if len(text) <= 72 or "(" not in text:
        return text
    name, _, rest = text.partition("(")
    inner = rest[: rest.rindex(")")]
    args, depth, cur = [], 0, ""
    for ch in inner:
        depth += ch in "[(" and 1 or ch in "])" and -1 or 0
        if ch == "," and depth == 0:
            args.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        args.append(cur.strip())
    return name + "(\n" + "".join(f"    {a},\n" for a in args) + ")"


def config_table(cls) -> tuple[str, int]:
    rows = dataclass_rows(cls)
    body = "".join(
        f"<tr><td><code>{html.escape(name)}</code></td>"
        f"<td><code>{html.escape(default)}</code></td>"
        f"<td>{inline_html(comment)}</td></tr>"
        for name, default, comment in rows
    )
    head = "<tr><th>Setting</th><th>Default</th><th>What it does</th></tr>"
    return f'<table class="bf-cfg"><thead>{head}</thead><tbody>{body}</tbody></table>', len(rows)


def build() -> tuple[str, int, int]:
    tools = {t.name: t for t in asyncio.run(server_mod.mcp.list_tools())}
    placed = [name for _, _, names in GROUPS for name in names]
    missing = sorted(set(tools) - set(placed))
    unknown = sorted(set(placed) - set(tools))
    duplicated = sorted({n for n in placed if placed.count(n) > 1})
    if missing or unknown or duplicated:
        raise SystemExit(
            f"make_web: place every tool exactly once in GROUPS.\n"
            f"  not placed: {missing}\n  not registered: {unknown}\n"
            f"  placed twice: {duplicated}"
        )

    out = [
        "---",
        "layout: ../../layouts/BifrostLayout.astro",
        'title: "Reference - Bifrost"',
        (
            f'description: "All {len(tools)} Bifrost tools with their arguments, grouped by '
            'task, and every configuration setting with its default."'
        ),
        "sidebar: true",
        'sidebarTitle: "Reference"',
        "---",
        "",
        "<!-- Generated by docs/make_web.py in the bifrost-mcp repository. Do not edit. -->",
        "",
        "# Reference",
        "",
        (
            f'<p class="bf-lead">All {len(tools)} tools the Bifrost MCP server registers, '
            "grouped by task, and every configuration setting with its default. Generated "
            "from the live tool registry and the configuration code, so it describes "
            "exactly what is there.</p>"
        ),
        "",
        (
            "A `?` after an argument marks it optional. Every tool that changes design "
            "data also takes `confirm` and refuses to run without `confirm=true`. The "
            "[guide](/bifrost/guide/) explains when to use which."
        ),
        "",
    ]
    # The at-a-glance index: each group and its tools, linked.
    out += ["| Group | Tools |", "|---|---|"]
    for i, (title, _, names) in enumerate(GROUPS, 1):
        anchor = slug(f"{i}. {title}")
        links = ", ".join(f"[`{n}`](#{slug(n)})" for n in names)
        out.append(f"| [{title}](#{anchor}) | {links} |")
    out.append("")

    for i, (title, blurb, names) in enumerate(GROUPS, 1):
        out += [f"## {i}. {title}", "", blurb, ""]
        for name in names:
            tool = tools[name]
            out += [f"### {name}", "", "```text", wrapped_signature(tool), "```", ""]
            out += [doc_html(tool.description or "No description."), ""]

    n = len(GROUPS) + 1
    out += [
        f"## {n}. Configuration",
        "",
        (
            "Settings live in `~/.config/bifrost-mcp/config.json` unless `VIRTUOSO_VNC_CONFIG` names "
            "another file, and the file is rewritten whenever calibration or a setting "
            "changes. Nothing in it is secret: the VNC password is read from the "
            "environment and never stored."
        ),
        "",
    ]
    settings = 0
    from bifrost_mcp import config as config_mod

    for section, cls_name, blurb in SETTINGS:
        table, count = config_table(getattr(config_mod, cls_name))
        settings += count
        out += [f"### {section}", "", blurb, "", table, ""]

    out += [
        "---",
        "",
        f"Generated from bifrost-mcp {__version__}: {len(tools)} tools, {settings} settings.",
        "",
    ]
    text = "\n".join(out)

    found = forbidden(text)
    if found:
        where = [name for name, t in tools.items() if forbidden(t.description or "")]
        raise SystemExit(
            f"make_web: refusing to publish {found}; in tools {where} "
            "or in a setting's comment. Fix the text at its source."
        )
    return text, len(tools), settings


def unit_test_count() -> int | None:
    """How many unit tests pytest collects now (integration tests apart)."""
    import subprocess
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests",
         "--ignore=tests/integration", "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, check=False)
    match = re.search(r"(\d+) tests? collected", done.stdout)
    return int(match.group(1)) if match else None


def integration_test_count() -> int | None:
    import subprocess
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/integration",
         "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, check=False)
    match = re.search(r"(\d+) tests? collected", done.stdout)
    return int(match.group(1)) if match else None


def facts() -> dict[str, int | None]:
    """What the site may say about the code, worked out from the code now."""
    _text, n_tools, n_settings = build()
    return {
        "tools": n_tools,
        "settings": n_settings,
        # Every definition, nested helpers included (ag_hierWalk is indented).
        "SKILL procedures": len(re.findall(
            r"^\s*procedure\(", (ROOT / "skill" / "agent.il").read_text(), re.MULTILINE)),
        "skills": len(list((ROOT / "plugin" / "skills").glob("*/SKILL.md"))),
        "commands": len(list((ROOT / "plugin" / "commands").glob("*.md"))),
        "unit tests": unit_test_count(),
        "live VNC tests": integration_test_count(),
    }


#: How the site states each fact: a number, maybe with a thousands comma, then
#: the noun. Each match is compared with facts(); "(\d+) tools" also catches
#: "the 124 tools" and "All 124 tools".
CLAIMS = {
    "tools": r"([\d,]+)\s+(?:Bifrost\s+)?tools\b",
    "settings": r"([\d,]+)\s+(?:configuration\s+)?settings\b",
    "SKILL procedures": r"([\d,]+)\s+SKILL\s+procedures\b",
    "skills": r"([\d,]+)\s+skills\b",
    "commands": r"([\d,]+)\s+(?:/bf-\*\s+)?commands\b",
    "unit tests": r"([\d,]+)\s+unit\s+tests\b",
    "live VNC tests": r"([\d,]+)\s+live\s+VNC\s+tests\b",
}


def stale_numbers(text: str, known: dict[str, int | None]) -> list[str]:
    """Every number on a page that no longer matches the code."""
    # A tag becomes a space: "<li>124 tools</li><li>48 ..." must not read "tools48".
    plain = html.unescape(re.sub(r"<[^>]+>", " ", text))
    out = []
    for name, pattern in CLAIMS.items():
        want = known.get(name)
        if want is None:
            continue
        for m in re.finditer(pattern, plain):
            said = int(m.group(1).replace(",", ""))
            if said != want:
                out.append(f"says {m.group(0)!r}, the code has {want}")
    return out


def check_built(directory: Path, known: dict[str, int | None] | None = None) -> int:
    """Scan the built site (every page, not only the reference) before a push.

    Two checks: nothing forbidden is published, and every count the site
    states about the code (tools, settings, SKILL procedures, skills,
    commands, unit and live VNC tests) is the count the code has now.
    """
    pages = sorted(directory.rglob("*.html"))
    known = facts() if known is None else known
    bad = {str(page): forbidden(page.read_text()) for page in pages}
    bad = {page: found for page, found in bad.items() if found}
    for page, found in bad.items():
        print(f"{page}: {found}")
    stale = {str(page): stale_numbers(page.read_text(), known) for page in pages}
    stale = {page: found for page, found in stale.items() if found}
    for page, found in stale.items():
        for line in found:
            print(f"{page}: {line}")
    print(f"make_web --check: {len(pages)} pages, {len(bad)} with forbidden text, "
          f"{len(stale)} with out-of-date numbers")
    return 1 if bad or stale or not pages else 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        raise SystemExit(check_built(Path(sys.argv[2])))
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    text, n_tools, n_settings = build()
    target = Path(sys.argv[1])
    target.write_text(text)
    print(f"{target}: {n_tools} tools, {n_settings} settings")
