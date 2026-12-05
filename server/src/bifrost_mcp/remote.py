"""Short shell snippets typed onto the EDA box.

Everything here has to survive being typed one keystroke at a time into an
unknown Bourne-ish shell, so it is POSIX sh, printable ASCII, free of ``!``
(history expansion) and short enough that a dropped keystroke is cheap to
retry.

The signal-bar helpers are the bootstrap: they let the laptop read an exact
value -- a checksum, a file size, a terminal geometry -- off the screen before
anything at all has been uploaded, and therefore before OCR would otherwise be
the only option.
"""

from __future__ import annotations

#: Paints one palette cell.  Split out so agsig stays under a typed line length
#: that is comfortable to retry.
AGC_FN = (
    "_agc(){ if [ \"$1\" -lt 8 ]; then printf '\\033[4%dm ' \"$1\"; "
    "else printf '\\033[10%dm ' \"$(($1-8))\"; fi; }"
)

#: Paints: red green blue white, one cell per hex digit, a checksum cell, then
#: two magenta cells.  The reader locates it by the prefix, so it works at any
#: font size, in any window, with no calibration. It first resets the
#: terminal's palette (OSC 104): an 8-bit pixel frame redefines all 256
#: colours, and a signal bar painted after one must still be red, green, blue.
AGSIG_FN = (
    "agsig(){ printf '\\033]104\\007\\033[41m \\033[42m \\033[44m \\033[47m '; s=0; "
    "for c in $(printf %s \"$1\" | sed 's/./& /g'); do v=$((0x$c)); s=$((s+v)); "
    "_agc \"$v\"; done; _agc $((s%16)); printf '\\033[45m \\033[45m \\033[0m\\n'; }"
)

#: Known-answer test for the two functions above.  If this round-trips, the
#: shell understood the definitions and every later checksum can be trusted.
AGSIG_SELFTEST_HEX = "0123456789abcdef"

#: Make the shell deterministic.  ``set +H`` matters because an interactive
#: bash would otherwise try to history-expand any ``!`` we type.
SHELL_SETUP = [
    "set +H 2>/dev/null; stty -ixon -ixoff 2>/dev/null; export LC_ALL=C",
    "unset PROMPT_COMMAND 2>/dev/null; PS1='AGSH$ '; PS2='> '",
]

#: Tried first so we land in a known shell even when the account's login shell
#: is tcsh, which is still common in EDA environments.
SHELL_BOOTSTRAP = "bash --noprofile --norc -i 2>/dev/null || true"


def checksum_cmd(path: str, algo: str = "auto") -> str:
    """Shell that paints the checksum of *path* as a signal bar.

    ``md5sum`` where available, ``cksum`` otherwise -- the latter is POSIX and
    present even on the most stripped-down RHEL image.  The digest is read back
    exactly through the colour channel, so a 32-character hex string never has
    to survive OCR.
    """
    quoted = sh_quote(path)
    if algo == "md5":
        return f"agsig $(md5sum {quoted} | cut -c1-32)"
    if algo == "cksum":
        return f"agsig $(cksum < {quoted} | awk '{{printf \"%08x\", $1}}')"
    return (
        f"if command -v md5sum >/dev/null 2>&1; then agsig $(md5sum {quoted} | cut -c1-32); "
        f"else agsig $(cksum < {quoted} | awk '{{printf \"%08x\", $1}}'); fi"
    )


def size_cmd(path: str) -> str:
    """Paint the byte size of *path* as eight hex cells."""
    quoted = sh_quote(path)
    return f"agsig $(wc -c < {quoted} | awk '{{printf \"%08x\", $1}}')"


def probe_cmd() -> str:
    """Paint the terminal's own ``cols rows`` as 4+4 hex cells."""
    return "agsig $(stty size 2>/dev/null | awk '{printf \"%04x%04x\", $2, $1}')"


def exists_cmd(path: str) -> str:
    """Paint ``00000001`` if *path* exists, ``00000000`` otherwise."""
    quoted = sh_quote(path)
    return f"if [ -e {quoted} ]; then agsig 00000001; else agsig 00000000; fi"


def sh_quote(value: str) -> str:
    """Single-quote for sh, without using any character we cannot type.

    ``$`` ``\\`` and backtick are all inert inside single quotes, and an
    embedded single quote is closed, escaped and reopened in the usual way.
    """
    if value == "":
        return "''"
    if all(c.isalnum() or c in "./_-+=:@%," for c in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


#: Capability bits reported by :func:`capabilities_cmd`, lowest bit first.
CAPABILITY_BITS = (
    "base64", "gzip", "md5sum", "watch", "openssl",
    "xterm", "od", "awk", "cksum", "tput", "sha1sum",
)


def capabilities_cmd(nonce: str) -> str:
    """One round trip that reports every remote utility we care about.

    Returns a shell command painting ``nonce`` followed by three hex digits
    whose bits are :data:`CAPABILITY_BITS`.  Cheaper and far more reliable than
    running ``which`` eleven times and reading the answers with OCR.
    """
    parts = ["v=0"]
    for i, tool in enumerate(CAPABILITY_BITS):
        parts.append(f"command -v {tool} >/dev/null 2>&1 && v=$((v+{1 << i}))")
    parts.append(f"agsig {nonce}$(printf %03x $v)")
    return "; ".join(parts)


def decode_capabilities(hex3: str) -> dict[str, bool]:
    value = int(hex3, 16)
    return {tool: bool(value & (1 << i)) for i, tool in enumerate(CAPABILITY_BITS)}


def sh_path(path: str) -> str:
    """Quote a path, but let ``~`` and ``$VAR`` keep their meaning.

    Remote paths in this project are things like ``~/.bifrost/agent.il`` and
    ``/tmp/ag_out_$USER.txt``; both need shell expansion to land in the right
    place.  Anything containing a character outside the safe set -- notably
    ``(``, backtick or a space -- is single-quoted instead, which disables
    expansion and with it any chance of accidental command substitution.
    """
    safe = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
               "/._-+=:@%,~$")
    if path and all(c in safe for c in path) and "$(" not in path:
        return path
    return sh_quote(path)
