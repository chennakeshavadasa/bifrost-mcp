"""The plugin: manifest, skills, commands, and that they name real tools.

The guard that matters here is the last one. The skills and commands tell the
model which tools to call, in prose. Rename a tool in server.py and nothing
fails -- the plugin just quietly instructs the model to call something that no
longer exists, and the failure surfaces in front of a user, mid-session,
against a real EDA machine. So the prose is checked against the live registry.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
import yaml

PLUGIN = Path(__file__).resolve().parent.parent / "plugin"
SKILLS = sorted((PLUGIN / "skills").iterdir())
COMMANDS = sorted((PLUGIN / "commands").glob("*.md"))
MARKDOWN = sorted(PLUGIN.rglob("*.md"))


def frontmatter(path: Path) -> dict:
    text = path.read_text()
    assert text.startswith("---\n"), f"{path.name} has no frontmatter"
    _, raw, _body = text.split("---", 2)
    data = yaml.safe_load(raw)
    assert isinstance(data, dict), f"{path.name} frontmatter is not a mapping"
    return data


@pytest.fixture(scope="module")
def tool_names() -> set[str]:
    from bifrost_mcp import server

    return {t.name for t in asyncio.run(server.mcp.list_tools())}


# ----------------------------------------------------------------- manifest
def test_manifest_is_valid_json_with_what_a_plugin_needs() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    for key in ("name", "version", "description"):
        assert manifest.get(key), f"plugin.json is missing {key}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])


def test_manifest_version_tracks_the_package() -> None:
    from bifrost_mcp import __version__

    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["version"] == __version__, (
        "plugin.json and the package disagree about the version"
    )


def test_manifest_launches_the_server_by_its_console_script() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    servers = manifest["mcpServers"]
    assert "bifrost" in servers
    command = servers["bifrost"]["command"]

    pyproject = (PLUGIN.parent / "server" / "pyproject.toml").read_text()
    assert f"{command} =" in pyproject, (
        f"plugin.json runs {command!r}, which pyproject.toml does not install"
    )


def test_the_password_is_taken_from_the_environment_not_the_manifest() -> None:
    raw = (PLUGIN / ".claude-plugin" / "plugin.json").read_text()
    env = json.loads(raw)["mcpServers"]["bifrost"].get("env", {})
    for key, value in env.items():
        assert value.startswith("${"), f"{key} looks hardcoded in plugin.json"


# ------------------------------------------------------------------- skills
@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.name)
def test_skill_frontmatter(skill: Path) -> None:
    data = frontmatter(skill / "SKILL.md")
    assert data["name"] == skill.name, "a skill's name must match its directory"
    assert set(data) <= {"name", "description"}, f"unexpected keys: {set(data)}"


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.name)
def test_skill_description_can_actually_trigger(skill: Path) -> None:
    description = frontmatter(skill / "SKILL.md")["description"]
    assert 80 <= len(description) <= 1024, (
        f"{skill.name}: {len(description)} chars -- too short to match a real "
        "request, or too long to be read"
    )
    assert re.search(r"\bUse (when|whenever)\b", description), (
        f"{skill.name}: the description should say when to use it, or it will "
        "trigger on the wrong things"
    )


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.name)
def test_skill_is_short_enough_to_be_read(skill: Path) -> None:
    lines = len((skill / "SKILL.md").read_text().splitlines())
    assert lines <= 200, (
        f"{skill.name} is {lines} lines. Past roughly this length a skill stops "
        "being followed and starts being skimmed -- split it."
    )


def test_skills_do_not_all_describe_the_same_thing() -> None:
    descriptions = [frontmatter(s / "SKILL.md")["description"] for s in SKILLS]
    assert len(set(descriptions)) == len(descriptions)


# ----------------------------------------------------------------- commands
@pytest.mark.parametrize("command", COMMANDS, ids=lambda p: p.stem)
def test_command_frontmatter(command: Path) -> None:
    data = frontmatter(command)
    assert data.get("description"), f"{command.name} needs a description"
    assert len(data["description"]) <= 160
    assert set(data) <= {"description", "argument-hint", "allowed-tools", "model"}


@pytest.mark.parametrize("command", COMMANDS, ids=lambda p: p.stem)
def test_command_taking_arguments_says_so(command: Path) -> None:
    text = command.read_text()
    body = text.split("---", 2)[2]
    if "$ARGUMENTS" in body or re.search(r"\$\d", body):
        assert frontmatter(command).get("argument-hint"), (
            f"{command.name} substitutes arguments but gives no argument-hint"
        )


def test_commands_are_namespaced() -> None:
    for command in COMMANDS:
        assert command.stem.startswith("bf-"), (
            f"{command.stem} would collide with other plugins' commands"
        )


# ------------------------------------------------------- the real guard
def _referenced_tools(text: str) -> set[str]:
    """Tool names the prose tells the model to call: `name(` or `name` alone."""
    called = set(re.findall(r"`([a-z_][a-z0-9_]*)\(", text))
    bare = set(re.findall(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`", text))
    return called | bare


# Identifiers that look like tools but are findings, result keys and settings.
NOT_TOOLS = frozenset({
    "pixel",  # the channel label in a result, written `pixel(4b,2f)`
    "schematic_wrapper",  # a cellview name
    "trust_on_first_use",  # an argument of configure_ssh
    "design_changes", "failing_spec",  # fields of a regression result
    "noise_pct",  # an argument of check_regression
    "structure_held", "still_to_do",  # fields of a migration result
    "simulations_dropped",  # a field of a high-sigma result
    "agent_scratch", "asymmetric_loading", "bandwidth_3db_hz", "bulk_tie",
    "dc_gain_db", "diff_pair_mismatch", "floating_gate", "gain_margin_db",
    "min_length_analog", "mirror_ratio_awkward", "mirror_unit_mismatch",
    "open_terminal", "phase_margin_deg", "ugbw_hz",
    # testbench parameters and result keys
    "bench_cell", "bias_voltage", "final_value_v", "still_ideal",
    "max_runs", "supply_values", "op_path",
    # farm arguments
    "free_licences", "via_primary",
})


@pytest.mark.parametrize("page", MARKDOWN, ids=lambda p: p.name)
def test_every_tool_the_plugin_names_exists(page: Path, tool_names) -> None:
    referenced = _referenced_tools(page.read_text())
    unknown = {
        name for name in referenced
        if name not in tool_names and name not in NOT_TOOLS
    }
    assert not unknown, (
        f"{page.relative_to(PLUGIN)} tells the model to call {sorted(unknown)}, "
        "which the server does not register"
    )


def test_the_exclusion_list_does_not_rot(tool_names) -> None:
    """A name added to NOT_TOOLS that later becomes a real tool would hide it."""
    assert not (NOT_TOOLS & tool_names), NOT_TOOLS & tool_names

    referenced: set[str] = set()
    for page in MARKDOWN:
        referenced |= _referenced_tools(page.read_text())
    assert NOT_TOOLS <= referenced, (
        f"NOT_TOOLS lists names nothing mentions: {sorted(NOT_TOOLS - referenced)}"
    )


def test_the_tools_a_first_session_depends_on_are_documented(tool_names) -> None:
    """Setup is the one path a user cannot discover by asking."""
    blob = "\n".join(p.read_text() for p in MARKDOWN)
    for name in ("vnc_connect", "set_point", "terminal_prepare", "skill_bootstrap",
                 "calibrate_pixel_channel", "verify_ciw", "load_skill", "status"):
        assert name in tool_names, f"{name} is no longer a tool"
        assert re.search(rf"\b{name}\b", blob), (
            f"{name} is needed to get started and no skill or command mentions it"
        )


# --------------------------------------------------- coverage, against drift
# Tools the plugin deliberately does not describe in prose: low-level
# primitives whose own MCP descriptions are the whole story, and which no
# workflow needs to be talked through. Everything else is a capability a user
# would want, and a capability nothing mentions is one the model will not use.
UNDOCUMENTED_ON_PURPOSE = frozenset({
    "check_and_save", "get_cell_properties", "journal_tail", "list_calibration",
    "profile_delete", "profile_list", "read_output",
    "set_write_libs", "skill_page", "terminal_run", "terminal_upload",
    "tx_list", "vnc_disconnect", "vnc_key", "vnc_reconnect", "vnc_type",
})


def test_a_new_capability_does_not_ship_without_the_plugin_knowing(tool_names) -> None:
    """3.1.0 added nine features; the commands stayed as they were for six.

    The skills were updated, so nothing failed and nothing looked wrong -- the
    plugin simply offered no way in to work the server could do. That is not
    visible from either side alone, so it is checked here.

    Adding a tool? Either mention it in a skill or command, or add it below
    with a reason. The point is the decision, not the list.
    """
    blob = "\n".join(p.read_text() for p in MARKDOWN)
    undocumented = {t for t in tool_names if not re.search(rf"\b{t}\b", blob)}

    new = undocumented - UNDOCUMENTED_ON_PURPOSE
    assert not new, (
        f"no skill or command mentions {sorted(new)}. Document it, or add it "
        "to UNDOCUMENTED_ON_PURPOSE if it is a primitive nobody drives directly."
    )

    stale = UNDOCUMENTED_ON_PURPOSE - set(tool_names)
    assert not stale, (
        f"UNDOCUMENTED_ON_PURPOSE lists tools that no longer exist: {sorted(stale)}"
    )

    now_documented = UNDOCUMENTED_ON_PURPOSE & (set(tool_names) - undocumented)
    assert not now_documented, (
        f"{sorted(now_documented)} is documented now -- remove it from "
        "UNDOCUMENTED_ON_PURPOSE so the list keeps meaning something."
    )


def test_every_skill_is_reachable_from_a_command(tool_names) -> None:
    """A skill triggers on its description; a command is how a user finds it."""
    commands = "\n".join(c.read_text() for c in COMMANDS)
    for skill in SKILLS:
        tools_it_names = _referenced_tools((skill / "SKILL.md").read_text())
        capabilities = (tools_it_names & tool_names) - {"status", "stop"}
        if not capabilities:
            continue
        assert capabilities & _referenced_tools(commands), (
            f"nothing in commands/ leads to {skill.name}: a user who does not "
            "already know the skill exists has no way to reach it"
        )


def test_the_readme_counts_what_is_actually_here() -> None:
    """These three numbers went stale twice. Cheaper to check than to remember."""
    readme = (PLUGIN.parent / "README.md").read_text()
    for label, count in (("skills", len(SKILLS)), ("commands", len(COMMANDS))):
        assert f"{count} {label}" in readme, (
            f"README does not say '{count} {label}'; there are {count} now"
        )
        # A stale count elsewhere in the file is the same mistake. Backticks
        # between the number and the noun hid one of these once.
        wrong = re.findall(rf"(\d+)\s+(?:`[^`]*`\s+)?{label}\b", readme)
        assert all(int(n) == count for n in wrong), (
            f"README also says {sorted(set(wrong))} {label}; there are {count}"
        )
