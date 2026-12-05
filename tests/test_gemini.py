"""The Gemini CLI extension in gemini/ is the plugin, repackaged, and never drifts from it.

scripts/make_gemini.py writes gemini/ from plugin/: the same skills, the commands
as TOML, and the MCP server with the VNC password taken from the environment.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

try:
    import tomllib                      # Python 3.11 and later
except ModuleNotFoundError:             # Python 3.10: the same parser, older name
    tomllib = pytest.importorskip("tomli")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import make_gemini


def test_the_extension_is_what_the_generator_writes() -> None:
    assert make_gemini.on_disk() == make_gemini.files(), "run: python3 scripts/make_gemini.py"


def test_every_skill_and_command_of_the_plugin_is_in_the_extension() -> None:
    skills = {p.parent.name for p in (ROOT / "plugin" / "skills").glob("*/SKILL.md")}
    commands = {p.stem for p in (ROOT / "plugin" / "commands").glob("*.md")}
    assert {p.parent.name for p in (ROOT / "gemini" / "skills").glob("*/SKILL.md")} == skills
    assert {p.stem for p in (ROOT / "gemini" / "commands").glob("*.toml")} == commands


def test_manifest_launches_the_same_server_and_keeps_the_password_out_of_files() -> None:
    m = json.loads((ROOT / "gemini" / "gemini-extension.json").read_text())
    plugin = json.loads((ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text())
    assert m["name"] == "bifrost" and m["version"] == plugin["version"]
    server = m["mcpServers"]["bifrost"]
    assert server["command"] == plugin["mcpServers"]["bifrost"]["command"]
    assert server["env"] == {"VNC_PASSWORD": "$VNC_PASSWORD"}
    (setting,) = m["settings"]
    assert setting["envVar"] == "VNC_PASSWORD" and setting["sensitive"] is True
    assert (ROOT / "gemini" / m["contextFileName"]).is_file()


def test_commands_are_valid_toml_with_arguments_passed_through() -> None:
    for toml in (ROOT / "gemini" / "commands").glob("*.toml"):
        d = tomllib.loads(toml.read_text())
        assert d["description"] and d["prompt"], toml.name
        assert "$ARGUMENTS" not in d["prompt"], toml.name
        md = (ROOT / "plugin" / "commands" / f"{toml.stem}.md").read_text()
        if "$ARGUMENTS" in md:
            assert "{{args}}" in d["prompt"], toml.name
