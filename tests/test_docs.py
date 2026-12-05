"""The generated documentation, checked against the code it describes.

A hand-maintained reference for 106 tools and seventy settings is wrong
within a week, and wrong documentation is worse than none: it is believed.
So both are generated, and this file fails the build when the checked-in copy
no longer matches what the generator produces.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
GENERATED = ("tools.md", "configuration.md")


@pytest.fixture(scope="module")
def regenerated(tmp_path_factory) -> dict[str, str]:
    """Run the generator and capture what it would write, without clobbering."""
    before = {name: (DOCS / name).read_text() for name in GENERATED}
    subprocess.run([sys.executable, str(DOCS / "make_reference.py")],
                   cwd=ROOT, check=True, capture_output=True)
    after = {name: (DOCS / name).read_text() for name in GENERATED}
    for name, text in before.items():
        if after[name] != text:
            (DOCS / name).write_text(text)      # leave the tree as we found it
    return after


@pytest.mark.parametrize("name", GENERATED)
def test_the_generated_reference_is_current(name: str, regenerated) -> None:
    current = (DOCS / name).read_text()
    assert current == regenerated[name], (
        f"docs/{name} is stale. Run:  python3 docs/make_reference.py"
    )


def test_every_tool_appears_in_the_reference() -> None:
    import asyncio
    sys.path.insert(0, str(ROOT / "server" / "src"))
    from bifrost_mcp import server

    listed = (DOCS / "tools.md").read_text()
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    missing = {n for n in names if f"`{n}(" not in listed}
    assert not missing, f"not in docs/tools.md: {sorted(missing)}"


def test_the_reference_does_not_invent_tools() -> None:
    import asyncio
    sys.path.insert(0, str(ROOT / "server" / "src"))
    from bifrost_mcp import server

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    documented = set(re.findall(r"^### `(\w+)\(", (DOCS / "tools.md").read_text(),
                                re.M))
    assert documented <= names, f"documented but absent: {sorted(documented - names)}"


def test_the_architecture_figure_is_current() -> None:
    """The generator refuses to write a figure with overlaps or diagonals."""
    svg = (DOCS / "architecture.svg").read_text()
    done = subprocess.run([sys.executable, str(DOCS / "make_architecture.py")],
                          cwd=ROOT, check=True, capture_output=True, text=True)
    after = (DOCS / "architecture.svg").read_text()
    if after != svg:
        (DOCS / "architecture.svg").write_text(svg)
    assert "clean:" in done.stdout, done.stdout
    assert after == svg, "docs/architecture.svg is stale. Run the generator."


@pytest.mark.parametrize("page", sorted(p.name for p in DOCS.glob("*.md")))
def test_internal_links_resolve(page: str) -> None:
    """A broken link in documentation is a small lie that compounds."""
    text = (DOCS / page).read_text()
    for target in re.findall(r"\]\((?!https?:)([^)#]+)", text):
        assert (DOCS / target).resolve().exists(), f"{page}: {target} does not exist"


def test_the_docs_index_lists_every_page() -> None:
    index = (DOCS / "README.md").read_text()
    for page in DOCS.glob("*.md"):
        if page.name == "README.md":
            continue
        assert page.name in index, (
            f"docs/{page.name} exists but docs/README.md does not link to it"
        )


def test_every_image_the_docs_show_exists() -> None:
    """A broken image in a README is the first thing a visitor sees."""
    import re as _re
    pages = [ROOT / "README.md", *DOCS.glob("*.md")]
    for page in pages:
        for src in _re.findall(r"!\[[^\]]*\]\((?!https?:)([^)]+)\)",
                               page.read_text()):
            target = (page.parent / src).resolve()
            assert target.exists(), f"{page.name} shows {src}, which is not there"
            assert target.stat().st_size > 0, f"{page.name}: {src} is empty"


def test_the_reference_does_not_depend_on_the_python_version() -> None:
    """CPython 3.13 dedents docstrings; 3.12 and earlier do not.

    Emitting raw docstring text made this file differ per interpreter, and
    the staleness check above then failed on three of four CI Pythons for a
    reason unrelated to staleness. The symptom was indented continuation
    lines inside the blockquotes, so that is what this looks for.
    """
    for line in (DOCS / "tools.md").read_text().splitlines():
        if line.startswith(">"):
            assert not line[1:].startswith("    "), (
                f"docstring indentation leaked into tools.md: {line!r}. "
                "make_reference.py must run descriptions through cleandoc."
            )
