#!/bin/sh
# ag_px.sh -- paint bytes as coloured terminal cells so a VNC client can read
# them back exactly, without OCR.
#
# Part of bifrost-mcp.  Runs on the EDA box.  Deliberately POSIX sh plus
# od/awk/cksum only: nothing here needs installing on a locked-down machine.
#
# Usage:
#   ag_px.sh cal   COLS ROWS                 calibration frame (pitch + palette)
#   ag_px.sh frame FILE SEQ IDX COLS ROWS BITS   one data frame of FILE
#
# ROWS is the number of *data* rows, one fewer than the terminal has.  The
# bottom line is left for the shell prompt and the echo of the next command,
# so neither can scroll the grid out from under the reader.  Auto-wrap is left
# disabled for the same reason: an over-long command overwrites the reserved
# line instead of scrolling the screen.
#   ag_px.sh size  FILE                      file size, as a signal bar
#   ag_px.sh sig   HEX                       arbitrary hex, as a signal bar
#   ag_px.sh probe                           terminal size, as a signal bar
#
# Exit status is meaningless to the caller (it cannot see it); everything the
# caller needs is on the screen.

set -u

ESC=$(printf '\033')
TMPD=${TMPDIR:-/tmp}/.agpx.$$
trap 'rm -rf "$TMPD" 2>/dev/null' EXIT INT TERM HUP

# Background colour for palette index $1 (0-15).
_agc() {
    if [ "$1" -lt 8 ]; then
        printf '%s[4%dm ' "$ESC" "$1"
    else
        printf '%s[10%dm ' "$ESC" "$(($1 - 8))"
    fi
}

# ---------------------------------------------------------------- signal bar
# prefix red/green/blue/white, one cell per hex digit, a checksum cell, then
# two magenta cells.  Self-locating: the reader finds the prefix anywhere on
# screen and derives the cell pitch from it, so no calibration is needed.
ag_signal() {
    printf '%s[41m %s[42m %s[44m %s[47m ' "$ESC" "$ESC" "$ESC" "$ESC"
    s=0
    for c in $(printf %s "$1" | sed 's/./& /g'); do
        v=$((0x$c))
        s=$((s + v))
        _agc "$v"
    done
    _agc $((s % 16))
    printf '%s[45m %s[45m %s[0m\n' "$ESC" "$ESC" "$ESC"
}

# ------------------------------------------------------------- calibration
ag_cal() {
    cols=$1; rows=$2
    awk -v cols="$cols" -v rows="$rows" -v esc="$ESC" '
    function bg(i) { return (i < 8) ? esc "[4" i "m" : esc "[10" (i - 8) "m" }
    BEGIN {
        out = esc "[?25l" esc "[?7l" esc "[0m" esc "[2J"
        for (r = 0; r < rows; r++) {
            out = out esc "[" (r + 1) ";1H"
            last = -1
            for (c = 0; c < cols; c++) {
                if (r < 8)            col = ((r + c) % 2) ? 2 : 1   # checkerboard
                else if (r < 8 + 16)  col = r - 8                   # palette ramp
                else                  col = 0
                if (col != last) { out = out bg(col); last = col }
                out = out " "
            }
        }
        # Park on the reserved line below the grid: the shell prompt and the
        # echo of the next command land there instead of on top of the data.
        out = out esc "[" (rows + 1) ";1H" esc "[2K" esc "[0m"
        printf "%s", out
    }'
}

# ------------------------------------------------------------- data frames
# Byte $1 as a printf octal escape, e.g. 166 -> \246
_oct() { printf '\\%03o' "$1"; }

ag_frame() {
    file=$1; seq=$2; idx=$3; cols=$4; rows=$5; bits=$6
    case "$bits" in 1|2|4) ;; *) ag_signal "ee01"; return ;; esac
    [ -r "$file" ] || { ag_signal "ee02"; return; }

    cap=$(( ((cols - 1) * (rows - 1) * bits) / 8 - 13 ))
    [ "$cap" -gt 0 ] || { ag_signal "ee03"; return; }

    size=$(wc -c < "$file" | tr -d ' ')
    total=$(( (size + cap - 1) / cap ))
    [ "$total" -gt 0 ] || total=1
    [ "$idx" -lt "$total" ] || idx=$((total - 1))
    [ "$idx" -ge 0 ] || idx=0
    off=$((idx * cap))

    mkdir -p "$TMPD" || { ag_signal "ee04"; return; }
    tail -c "+$((off + 1))" "$file" 2>/dev/null | head -c "$cap" > "$TMPD/pay"
    plen=$(wc -c < "$TMPD/pay" | tr -d ' ')

    # body = magic(2) ver(1) seq(2) idx(1) total(1) len(2) payload
    printf "$(_oct 166)$(_oct 28)$(_oct 1)$(_oct $((seq / 256 % 256)))$(_oct $((seq % 256)))$(_oct $((idx % 256)))$(_oct $((total % 256)))$(_oct $((plen / 256 % 256)))$(_oct $((plen % 256)))" > "$TMPD/body"
    cat "$TMPD/pay" >> "$TMPD/body"

    ck=$(cksum < "$TMPD/body" | awk '{print $1}')
    printf "$(_oct $((ck / 16777216 % 256)))$(_oct $((ck / 65536 % 256)))$(_oct $((ck / 256 % 256)))$(_oct $((ck % 256)))" > "$TMPD/frame"
    cat "$TMPD/body" >> "$TMPD/frame"

    od -An -v -tu1 < "$TMPD/frame" | awk -v cols="$cols" -v rows="$rows" \
        -v bits="$bits" -v esc="$ESC" '
    function bg(i) { return (i < 8) ? esc "[4" i "m" : esc "[10" (i - 8) "m" }
    { for (i = 1; i <= NF; i++) b[nb++] = $i + 0 }
    END {
        # palette indices that carry data, by symbol size
        if (bits == 4)      { n = 16; for (i = 0; i < 16; i++) P[i] = i }
        else if (bits == 2) { n = 4;  P[0] = 0; P[1] = 1; P[2] = 2; P[3] = 7 }
        else                { n = 2;  P[0] = 0; P[1] = 7 }
        per = 8 / bits
        ns = 0
        for (i = 0; i < nb; i++) {
            v = b[i]
            for (j = per - 1; j >= 0; j--) {
                d = int(v / (2 ^ (j * bits))) % n
                S[ns++] = d
            }
        }
        out = esc "[?25l" esc "[?7l" esc "[0m" esc "[2J"
        k = 0
        for (r = 0; r < rows; r++) {
            out = out esc "[" (r + 1) ";1H"
            last = -1
            for (c = 0; c < cols; c++) {
                if (r == 0)      sym = c % n          # sync ramp
                else if (c == 0) sym = r % 2          # clock track
                else             { sym = (k < ns) ? S[k] : 0; k++ }
                col = P[sym]
                if (col != last) { out = out bg(col); last = col }
                out = out " "
            }
        }
        out = out esc "[" (rows + 1) ";1H" esc "[2K" esc "[0m"
        printf "%s", out
    }'
}

# ------------------------------------------------------------------- main
cmd=${1:-}
case "$cmd" in
    cal)   ag_cal "${2:-80}" "${3:-24}" ;;
    frame) ag_frame "${2:-}" "${3:-0}" "${4:-0}" "${5:-80}" "${6:-24}" "${7:-4}" ;;
    size)
        if [ -r "${2:-}" ]; then
            ag_signal "$(wc -c < "$2" | tr -d ' ' | awk '{printf "%08x", $1}')"
        else
            ag_signal "ffffffff"
        fi ;;
    sig)   ag_signal "${2:-0}" ;;
    reset) printf '%s[?25h%s[?7h%s[0m%s[2J%s[H' "$ESC" "$ESC" "$ESC" "$ESC" "$ESC" ;;
    probe)
        sz=$(stty size 2>/dev/null || echo "24 80")
        ag_signal "$(echo "$sz" | awk '{printf "%04x%04x", $2, $1}')" ;;
    *)     ag_signal "ee00" ;;
esac
