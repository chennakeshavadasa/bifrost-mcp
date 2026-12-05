"""The remote shell: what runs without asking, and what never runs at all."""

from __future__ import annotations

import pytest

from bifrost_mcp.errors import PolicyViolation, VVError
from bifrost_mcp.shell import (
    READ_ONLY,
    ShellResult,
    _split_marker,
    first_word,
    is_read_only,
    vet,
)


@pytest.mark.parametrize("command", [
    "ls -la /proj", "cat sim.log", "grep -c ERROR run.log",
    "find /proj -name '*.cdb'", "md5sum a.gds", "wc -l netlist",
    "head -50 x; tail -50 x", "grep ERROR log | wc -l", "ls && cat f",
    "cat f 2>/dev/null", "LC_ALL=C sort f", "df -h", "which strmout",
    "/usr/bin/cat f",
])
def test_reading_commands_run_without_ceremony(command: str) -> None:
    assert is_read_only(command)


@pytest.mark.parametrize("command", [
    "rm f", "mv a b", "chmod 755 f", "sos ci -r cell", "strmout -t template",
    "cat f > g", "echo x >> f", "ls | sh", "ls | xargs rm",
    "find . -exec rm {} ;", "find . -delete", "echo $(whoami)",
    "cat `which ls`", "python script.py", "make install",
])
def test_anything_that_could_change_things_needs_confirmation(command: str) -> None:
    assert not is_read_only(command)


@pytest.mark.parametrize("command", [
    "rm -rf /proj/design", "rm -fr /", "mkfs.ext4 /dev/sda1",
    "dd if=/dev/zero of=/dev/sda", "shutdown -h now", "reboot",
    "chmod -R 777 /", "chown -R me /", ":(){ :|:& };:",
])
def test_the_never_list_is_refused_outright(command: str) -> None:
    """Not 'dangerous if misused' -- no legitimate place in an agent session."""
    with pytest.raises(PolicyViolation, match="never-run list"):
        vet(command)


def test_a_multi_line_command_is_refused() -> None:
    with pytest.raises(VVError, match="single line"):
        vet("echo one\necho two")


def test_an_empty_command_is_refused() -> None:
    with pytest.raises(VVError, match="empty"):
        vet("   ")


def test_a_destructive_command_is_refused_even_with_confirm(tmp_path) -> None:
    """vet runs before the confirmation check, on purpose."""
    with pytest.raises(PolicyViolation):
        vet("rm -rf /proj")


@pytest.mark.parametrize("command,expected", [
    ("ls -la", "ls"), ("/usr/bin/md5sum f", "md5sum"),
    ("LC_ALL=C VAR=1 sort f", "sort"), ("", ""),
])
def test_the_first_real_word_is_found(command: str, expected: str) -> None:
    assert first_word(command) == expected


def test_every_read_only_name_is_a_bare_command() -> None:
    assert all("/" not in name and " " not in name for name in READ_ONLY)


# -- the exit-code marker ---------------------------------------------------
def test_the_exit_code_is_split_off_the_output() -> None:
    code, out = _split_marker("line one\nline two\nAGRC=0\n")
    assert code == 0 and out == "line one\nline two"


def test_a_non_zero_exit_code_survives() -> None:
    code, out = _split_marker("ls: cannot access 'x'\nAGRC=2\n")
    assert code == 2 and "cannot access" in out


def test_output_that_itself_contains_the_marker_uses_the_last_one() -> None:
    """A log that mentions AGRC= must not be mistaken for the real marker."""
    code, out = _split_marker("the script printed AGRC=99 for fun\nAGRC=0\n")
    assert code == 0
    assert "AGRC=99" in out


def test_a_missing_marker_returns_none_rather_than_guessing() -> None:
    code, out = _split_marker("output with no marker at all\n")
    assert code is None and "no marker" in out


def test_result_renders_for_the_agent() -> None:
    result = ShellResult(command="ls", exit_code=0, stdout="a\nb",
                         bytes_read=12, seconds=1.2, frames=1)
    payload = result.as_dict()
    assert payload["ok"] is True and payload["exact"] is True
    assert payload["output"] == "a\nb"


def test_a_failing_command_is_not_ok() -> None:
    assert ShellResult(command="x", exit_code=1, stdout="").ok is False
    assert ShellResult(command="x", exit_code=None, stdout="").ok is False
