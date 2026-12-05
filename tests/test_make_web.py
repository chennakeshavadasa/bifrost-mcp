"""The website exporter: every tool placed, nothing forbidden published.

docs/make_web.py writes the public reference page. Its two refusals are the
point of it: a tool that is not placed in a group, and text that must never be
published. Both are tested here, along with the HTML it emits, because the
site's markdown would otherwise curl the quotes in a copyable example.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "docs"))

import make_web


@pytest.fixture(scope="module")
def page() -> tuple[str, int, int]:
    return make_web.build()


def test_every_tool_is_placed_exactly_once(page) -> None:
    text, tools, settings = page
    assert tools > 100 and settings > 50
    assert text.count("\n### ") >= tools


def test_an_unplaced_tool_stops_the_export(monkeypatch) -> None:
    groups = [(t, b, [n for n in names if n != "status"]) for t, b, names in make_web.GROUPS]
    monkeypatch.setattr(make_web, "GROUPS", groups)
    with pytest.raises(SystemExit, match="not placed: \\['status'\\]"):
        make_web.build()


@pytest.mark.parametrize("text", [
    "a 90 nm process", "a 65nm node", "l=45n", "min_length=4.5e-08",
    "one \u2014 two", "one \u2013 two",
])
def test_node_details_and_long_dashes_are_refused(text: str) -> None:
    assert make_web.forbidden(text)


@pytest.mark.parametrize("text", [
    "testbench_script", "bench_cell", "30nA", "1.5e-07", "a 2 V supply", "one - two",
])
def test_ordinary_text_is_not_refused(text: str) -> None:
    assert make_web.forbidden(text) == []


def test_company_names_are_checked_without_being_written_down() -> None:
    source = Path(make_web.__file__).read_text()
    for digest in make_web.FORBIDDEN_WORDS:
        assert len(digest) == 16 and digest in source
    # The check is on whole words, case-insensitively, by digest.
    word = "bifrostdemo"
    assert make_web.forbidden(word) == []
    import hashlib
    make_web.FORBIDDEN_WORDS.add(hashlib.sha256(word.encode()).hexdigest()[:16])
    try:
        assert make_web.forbidden(f"at {word.upper()}.") == [word]
    finally:
        make_web.FORBIDDEN_WORDS.discard(hashlib.sha256(word.encode()).hexdigest()[:16])


def test_the_page_published_is_clean(page) -> None:
    assert make_web.forbidden(page[0]) == []


def test_examples_keep_straight_quotes_and_markup_is_escaped() -> None:
    html = make_web.inline_html('give {"dc": 1} -- or `"<x>"`, **bold**, *em* and a<b')
    assert '{"dc": 1} - or' in html
    assert "<code>\"&lt;x&gt;\"</code>" in html
    assert "<strong>bold</strong>" in html and "<em>em</em>" in html
    assert "a&lt;b" in html


def test_a_docstring_becomes_one_html_block_with_no_blank_line() -> None:
    doc = "Lead line\nthat wraps.\n\nroles maps:\n  {\"supply\": 0.9}\n  {\"ground\": true}\nThen more."
    html = make_web.doc_html(doc)
    assert "\n\n" not in html
    assert html.startswith('<div class="bf-doc"><p class="bf-doc__lead">Lead line that wraps.</p>')
    assert '<pre class="bf-doc__ex"><code>{"supply": 0.9}\n{"ground": true}</code></pre>' in html
    assert html.endswith("<p>Then more.</p></div>")


def test_long_signatures_wrap_at_top_level_commas_only() -> None:
    class Tool:
        name = "gmid_characterise"
    text = make_web.wrapped_signature(Tool)
    lines = text.split("\n")
    assert lines[0] == "gmid_characterise("
    assert any("dict[str, float]" in line for line in lines)   # not split inside brackets
    assert lines[-1] == ")"


def test_check_mode_scans_built_pages(tmp_path: Path, capsys) -> None:
    known = {"tools": 124}
    (tmp_path / "ok.html").write_text("<p>demo_lib/ota_5t, all 124 tools</p>")
    assert make_web.check_built(tmp_path, known) == 0
    (tmp_path / "bad.html").write_text("<p>a 90 nm process</p>")
    assert make_web.check_built(tmp_path, known) == 1
    assert "bad.html" in capsys.readouterr().out
    assert make_web.check_built(tmp_path / "empty", known) == 1   # nothing built is not a pass


def test_a_number_the_code_has_outgrown_fails_the_check(tmp_path: Path, capsys) -> None:
    known = {"tools": 124, "unit tests": 1321, "skills": 8, "commands": 15,
             "SKILL procedures": 48, "settings": 77, "live VNC tests": 30}
    page = ("<li><b>124</b> tools</li><li><b>48</b> SKILL procedures</li>"
            "<li><b>8</b> skills, <b>15</b> /bf-* commands</li>"
            "<li><b>1,321</b> unit tests, <b>30</b> live VNC tests</li>")
    assert make_web.stale_numbers(page, known) == []
    old = page.replace("1,321", "~1,200").replace("124", "115")
    stale = make_web.stale_numbers(old, known)
    assert any("115" in s and "124" in s for s in stale)
    assert any("1,200" in s and "1321" in s for s in stale)
    (tmp_path / "old.html").write_text(old)
    assert make_web.check_built(tmp_path, known) == 1
    assert "out-of-date numbers" in capsys.readouterr().out


def test_the_facts_are_read_from_the_code() -> None:
    f = make_web.facts()
    assert f["tools"] > 100 and f["settings"] > 50
    assert f["skills"] == 8 and f["commands"] == 15 and f["SKILL procedures"] >= 40
    assert f["unit tests"] and f["unit tests"] > 1000


def test_the_repositorys_own_docs_state_current_counts() -> None:
    """README and docs say how many tools, skills, commands and procedures there are.

    Unit tests are left out on purpose: the docs say "1,300+" so that adding a
    test does not need a README edit. The website states the exact number, and
    make_web --check holds it to the code before every push.
    """
    known = dict(make_web.facts())
    known["unit tests"] = None
    root = Path(make_web.__file__).resolve().parent.parent
    docs = [root / "README.md", root / "HANDOFF.md", *sorted((root / "docs").glob("*.md"))]
    stale = {str(p.relative_to(root)): make_web.stale_numbers(p.read_text(), known)
             for p in docs if p.name != "tools.md"}
    assert not {p: s for p, s in stale.items() if s}
