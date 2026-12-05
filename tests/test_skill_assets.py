"""agent.il and ag_px.sh: the parts that can be checked without Virtuoso.

SKILL cannot run here, so these tests cover the failure modes that do not need
an interpreter: syntax that would not load, arithmetic that must agree with the
laptop, and promises the project makes about what the SKILL will never do.
"""

from __future__ import annotations

import re
import subprocess
import zlib
from pathlib import Path

import pytest

from bifrost_mcp import assets, skillcheck

REPO_ROOT = Path(__file__).resolve().parents[1]


# -- static checks ----------------------------------------------------------
def test_agent_il_passes_its_own_checker(agent_il: str) -> None:
    report = skillcheck.check(agent_il)
    assert report.ok, report.render()
    assert len(report.procedures) >= 30


def test_every_entry_point_the_server_calls_exists(agent_il: str) -> None:
    """ciw.py builds these names; a rename must break a test, not a session."""
    names = set(skillcheck.check(agent_il).procedures)
    required = {
        "ag_rq", "ag_ping", "ag_page", "ag_emit", "ag_adler", "ag_wrap",
        "ag_listLibs", "ag_listCells", "ag_listViews", "ag_getSch", "ag_getInst",
        "ag_cat", "ag_setParam", "ag_check", "ag_checkAndSave", "ag_copyCell",
        "ag_runOcean", "ag_startViewer", "ag_setWriteLibs", "ag_setDryRun",
    }
    assert required <= names, required - names


def test_the_skill_contains_nothing_destructive(agent_il: str) -> None:
    # Comments are stripped first: the file's own header names these functions
    # in the course of promising it never calls them.
    code = assets.strip_skill_comments(agent_il)
    for name in skillcheck.DESTRUCTIVE:
        assert name not in code, f"{name} must never appear in agent.il"
    assert "ddDeleteObj" in agent_il, "the promise should still be documented"


def test_the_skill_is_typeable(agent_il: str, ag_px_sh: str) -> None:
    from bifrost_mcp import keymap

    keymap.check_text(agent_il)
    keymap.check_text(ag_px_sh)


def test_stripping_comments_keeps_it_valid(agent_il: str) -> None:
    stripped = assets.strip_skill_comments(agent_il)
    report = skillcheck.check(stripped)
    assert report.ok, report.render()
    assert set(report.procedures) == set(skillcheck.check(agent_il).procedures)
    assert len(stripped) < len(agent_il)


def test_stripping_does_not_touch_semicolons_inside_strings() -> None:
    source = 'procedure( f()\n  system("a ; b ; c")  ; a real comment\n)\n'
    stripped = assets.strip_skill_comments(source)
    assert 'system("a ; b ; c")' in stripped
    assert "a real comment" not in stripped


def test_checker_catches_what_it_claims_to() -> None:
    assert not skillcheck.check("procedure( f(x) (((").ok
    assert not skillcheck.check('procedure( f(x) "unterminated\n)').ok
    assert not skillcheck.check("procedure( f(x) let ((a 1)) a)").ok
    assert not skillcheck.check('procedure( f(x) ddDeleteObj(x))').ok
    assert not skillcheck.check("procedure( f(x) x)\nµ").ok
    assert skillcheck.check("procedure( f(x) let( (a 1) a))").ok


def test_checker_points_at_the_offending_line() -> None:
    report = skillcheck.check("procedure( a(x) x)\nprocedure( b(y)\n  let (y)\n)\n")
    assert any("line 3" in e for e in report.errors)


# -- the checksum both sides compute ---------------------------------------
def _extract_ascii_table(agent_il: str) -> str:
    match = re.search(r"ag_ascii = strcat\((.*?)\)\n", agent_il, re.S)
    assert match, "ag_ascii is no longer built with strcat"
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', match.group(1))
    return "".join(p.encode().decode("unicode_escape") for p in parts)


def test_the_skill_ascii_table_is_complete(agent_il: str) -> None:
    table = _extract_ascii_table(agent_il)
    assert table == "".join(chr(c) for c in range(32, 127))
    assert len(set(table)) == len(table), "duplicates would break ag_code"


def test_skill_adler_matches_zlib(agent_il: str) -> None:
    """Transliterate ag_adler and check it against the laptop's zlib.

    If these ever disagree, every single command is rejected as corrupted.
    """
    table = _extract_ascii_table(agent_il)

    def ag_code(ch: str) -> int:
        pos = table.find(ch)
        return 31 + pos + 1 if pos >= 0 else 0

    def ag_adler(text: str) -> tuple[int, int]:
        a, b = 1, 0
        for ch in text:
            a += ag_code(ch)
            if a >= 65521:
                a -= 65521
            b += a
            if b >= 65521:
                b -= 65521
        return a, b

    import random

    rng = random.Random(4)
    alphabet = "".join(chr(c) for c in range(32, 127))
    cases = ["", "a", 'ag_getSch("demo_lib" "ota")', 'ag_cat("/tmp/x")', "z" * 9000]
    cases += ["".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 400)))
              for _ in range(300)]
    for text in cases:
        a, b = ag_adler(text)
        assert (b << 16 | a) == zlib.adler32(text.encode("ascii")), repr(text[:30])


def test_the_single_subtraction_is_enough(agent_il: str) -> None:
    """ag_adler drops modulo for portability; prove the shortcut is sound."""
    code = assets.strip_skill_comments(agent_il)
    assert "modulo" not in code and "remainder" not in code
    # a < 65521 and the largest character code is 126, so a + c < 65647.
    assert 65520 + 126 < 2 * 65521
    # b < 65521 and a < 65521, so b + a < 131042.
    assert 65520 + 65520 < 2 * 65521


# -- the shell renderer -----------------------------------------------------
def test_ag_px_is_valid_posix_sh(repo) -> None:
    for shell in ("sh", "dash", "bash"):
        import shutil

        if shutil.which(shell):
            done = subprocess.run([shell, "-n", str(repo / "skill" / "ag_px.sh")],
                                  capture_output=True, timeout=30)
            assert done.returncode == 0, f"{shell}: {done.stderr.decode()}"


def test_ag_px_uses_only_portable_utilities(ag_px_sh: str) -> None:
    for tool in ("od ", "awk ", "cksum", "wc -c", "tail -c", "head -c"):
        assert tool in ag_px_sh
    for luxury in ("python", "perl", "xxd", "base32", "bc "):
        assert luxury not in ag_px_sh


@pytest.mark.parametrize("bits", [1, 2, 4])
def test_the_renderer_emits_a_correct_sync_ramp(repo, tmp_path, bits: int) -> None:
    payload = tmp_path / "p.txt"
    payload.write_bytes(b"sync ramp check\n")
    out = subprocess.run(
        ["sh", str(repo / "skill" / "ag_px.sh"), "frame", str(payload),
         "4660", "0", "64", "20", str(bits)],
        capture_output=True, timeout=60).stdout.decode()
    from bifrost_mcp.colorchan import SYMBOL_INDICES

    indices = SYMBOL_INDICES[bits]
    codes = [seg.split("m")[0] for seg in out.split("\x1b[")[1:]]
    body = codes[codes.index("1;1H") + 1:]
    wanted = []
    for j in range(min(8, 64)):
        idx = indices[j % len(indices)]
        wanted.append(f"4{idx}" if idx < 8 else f"10{idx - 8}")
    assert body[:len(wanted)] == wanted


def test_the_renderer_reserves_the_prompt_line(repo, tmp_path) -> None:
    """The grid must stop one line short, or the next prompt scrolls it away."""
    payload = tmp_path / "p.txt"
    payload.write_bytes(b"x" * 100)
    out = subprocess.run(
        ["sh", str(repo / "skill" / "ag_px.sh"), "frame", str(payload),
         "1", "0", "40", "12", "4"],
        capture_output=True, timeout=60).stdout.decode()
    assert "\x1b[13;1H" in out                 # parked on the row below the grid
    assert "\x1b[14;1H" not in out
    assert "\x1b[?7l" in out                   # auto-wrap off: no scrolling
    assert "\x1b[?25l" in out                  # cursor hidden: no stray cell


def test_the_renderer_signals_errors_rather_than_failing_silently(repo) -> None:
    out = subprocess.run(
        ["sh", str(repo / "skill" / "ag_px.sh"), "frame",
         "/nonexistent/file", "1", "0", "80", "24", "4"],
        capture_output=True, timeout=60).stdout.decode()
    assert "\x1b[41m" in out                   # a signal bar, not a blank screen


def test_a_checkout_uses_its_own_skill_not_the_packaged_copy(repo) -> None:
    """An editable install leaves a copy of skill/ in the package directory.

    That copy goes stale the moment agent.il is edited, and skill_bootstrap
    would type it onto the EDA box. From a checkout, skill/ must win.
    """
    from bifrost_mcp import assets

    assets.skill_dir.cache_clear()
    try:
        assert assets.skill_dir() == repo / "skill"
        assert assets.read_asset("agent.il") == (repo / "skill" / "agent.il").read_text()
    finally:
        assets.skill_dir.cache_clear()


@pytest.mark.parametrize("script", sorted((REPO_ROOT / "examples" / "ocean").glob("*.ocn")),
                         ids=lambda p: p.name)
def test_example_ocean_scripts_pass_the_static_checks(script) -> None:
    """run_ocean starts OCEAN with -nograph, and return() needs a prog."""
    from bifrost_mcp.skillcheck import check

    text = script.read_text()
    report = check(text)
    assert report.ok, report.render()
    code = assets.strip_skill_comments(text)
    assert "hiGetCurrentWindow" not in code, "there is no window under -nograph"
    if "return(" in code:
        assert "prog(" in code, "return() works only inside prog"
