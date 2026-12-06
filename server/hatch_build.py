"""Put the SKILL assets inside the package at build time.

skill/agent.il and skill/ag_px.sh live at the repository root, because they
are the headline artefacts and that is where a reader expects them. The wheel
needs them inside the package so an installed copy can find its own files.

Copying them in with a build hook, rather than a force-include of "../skill",
is what makes an sdist work: `python -m build` produces an sdist and then
builds the wheel *from the extracted sdist*, where "../skill" does not exist.
The hook copies from the repository when it is there and uses what the sdist
already carries when it is not.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

ASSETS = ("agent.il", "ag_px.sh", "ag_relay.sh", "ag_tcp.py")


class SkillAssetHook(BuildHookInterface):
    PLUGIN_NAME = "skill-assets"

    def initialize(self, version: str, build_data: dict) -> None:
        root = Path(self.root)
        destination = root / "src" / "bifrost_mcp" / "skill"
        destination.mkdir(parents=True, exist_ok=True)
        source = root.parent / "skill"
        missing = []
        for name in ASSETS:
            candidate = source / name
            if candidate.is_file():
                shutil.copy2(candidate, destination / name)
            elif not (destination / name).is_file():
                missing.append(name)
        if missing:
            raise FileNotFoundError(
                "cannot find the SKILL assets "
                + ", ".join(missing)
                + f". Looked in {source} and {destination}."
            )
