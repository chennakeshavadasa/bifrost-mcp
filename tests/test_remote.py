"""The shell snippets, proved against real shells rather than assumed."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from bifrost_mcp import remote as R

SHELLS = [s for s in ("sh", "bash", "dash", "ksh") if shutil.which(s)]


def test_the_snippets_are_typeable() -> None:
    """Everything typed over RFB must be printable ASCII."""
    from bifrost_mcp import keymap

    for snippet in [R.AGC_FN, R.AGSIG_FN, R.SHELL_BOOTSTRAP, *R.SHELL_SETUP,
                    R.capabilities_cmd("ab12"), R.checksum_cmd("/tmp/x"),
                    R.size_cmd("/tmp/x"), R.probe_cmd()]:
        keymap.check_text(snippet)
        assert "!" not in snippet, "history expansion would fire in an interactive bash"


@pytest.mark.parametrize("shell", SHELLS)
def test_signal_helpers_run_in_every_bourne_shell(shell: str) -> None:
    script = f"{R.AGC_FN}\n{R.AGSIG_FN}\nagsig {R.AGSIG_SELFTEST_HEX}\n"
    done = subprocess.run([shell, "-c", script], capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = done.stdout.decode()
    # The terminal's palette is put back first (OSC 104): an 8-bit pixel frame
    # may have redefined it, and the bar's colours must be the default ones.
    assert out.startswith("\x1b]104\x07\x1b[41m \x1b[42m \x1b[44m \x1b[47m ")
    assert out.rstrip().endswith("\x1b[0m")
    # 4 prefix + 16 data + 1 checksum + 2 suffix cells
    assert out.count("m ") == 23


@pytest.mark.parametrize("shell", SHELLS)
def test_the_bar_encodes_the_value_and_its_checksum(shell: str) -> None:
    script = f"{R.AGC_FN}\n{R.AGSIG_FN}\nagsig beef\n"
    out = subprocess.run([shell, "-c", script], capture_output=True,
                         timeout=30).stdout.decode()
    codes = [seg.split("m")[0] for seg in out.split("\x1b[")[1:]]
    # b=11 -> bright yellow (103), e=14 -> bright cyan (106), f=15 -> 107
    assert codes[4:8] == ["103", "106", "106", "107"]
    checksum = (0xB + 0xE + 0xE + 0xF) % 16          # 54 % 16 = 6 -> cyan
    assert checksum == 6
    assert codes[8] == (f"4{checksum}" if checksum < 8 else f"10{checksum - 8}")

    # and once more with a checksum that lands in the bright half
    bright = subprocess.run(
        [shell, "-c", f"{R.AGC_FN}\n{R.AGSIG_FN}\nagsig ff\n"],
        capture_output=True, timeout=30).stdout.decode()
    bright_codes = [seg.split("m")[0] for seg in bright.split("\x1b[")[1:]]
    assert (0xF + 0xF) % 16 == 14
    assert bright_codes[6] == "106"


@pytest.mark.parametrize("shell", SHELLS)
def test_capability_probe_reports_the_truth(shell: str) -> None:
    script = (
        '_agc(){ :; }\nagsig(){ printf "SIG:%s\\n" "$1"; }\n'
        + R.capabilities_cmd("ab12")
    )
    out = subprocess.run([shell, "-c", script], capture_output=True,
                         timeout=30).stdout.decode().strip()
    assert out.startswith("SIG:ab12")
    caps = R.decode_capabilities(out[len("SIG:ab12"):])
    assert caps["awk"] and caps["od"] and caps["cksum"]
    assert caps["base64"] == bool(shutil.which("base64"))


def test_capability_bits_round_trip() -> None:
    for value in (0, 1, 0x7FF, 0x2A5):
        caps = R.decode_capabilities(f"{value:03x}")
        back = sum(1 << i for i, t in enumerate(R.CAPABILITY_BITS) if caps[t])
        assert back == value


# -- quoting ---------------------------------------------------------------
@pytest.mark.parametrize("path,expect_expansion", [
    ("~/.bifrost/agent.il", True),
    ("/tmp/ag_out_$USER.txt", True),
    ("/tmp/plain.txt", True),
    ("/tmp/with space.txt", False),
    ("/tmp/semi;colon", False),
    ("/tmp/$(whoami)", False),
    ("/tmp/back`tick`", False),
    ("/tmp/quote'd", False),
])
def test_sh_path_expands_only_what_is_safe(path: str, expect_expansion: bool) -> None:
    quoted = R.sh_path(path)
    assert quoted.startswith("'") is not expect_expansion


@pytest.mark.parametrize("shell", SHELLS)
def test_quoted_paths_cannot_execute_anything(shell: str) -> None:
    """A path is a path, even when it looks like a command."""
    nasty = "/tmp/$(touch /tmp/vv_should_not_exist)"
    script = f"printf %s {R.sh_path(nasty)}"
    out = subprocess.run([shell, "-c", script], capture_output=True,
                         timeout=30).stdout.decode()
    assert out == nasty
    import os

    assert not os.path.exists("/tmp/vv_should_not_exist")


@pytest.mark.parametrize("shell", SHELLS)
def test_tilde_and_user_really_do_expand(shell: str) -> None:
    out = subprocess.run(
        [shell, "-c", f"printf %s {R.sh_path('~/x')}"], capture_output=True, timeout=30
    ).stdout.decode()
    assert out.endswith("/x") and not out.startswith("~")


def test_sh_quote_handles_embedded_quotes() -> None:
    assert R.sh_quote("it's") == "'it'\\''s'"
    assert R.sh_quote("") == "''"
