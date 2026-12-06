#!/bin/sh
# ag_px.sh -- paint bytes as coloured terminal cells so a VNC client can read
# them back exactly, without OCR.
#
# Part of bifrost-mcp.  Runs on the EDA box.  Deliberately POSIX sh plus
# od/awk/cksum only: nothing here needs installing on a locked-down machine.
#
# Usage:
#   ag_px.sh cal   COLS ROWS                 calibration frame (pitch + palette)
#   ag_px.sh cal8  COLS ROWS                 the 256 colours of 8-bit cells, one per cell
#   ag_px.sh frame FILE SEQ IDX COLS ROWS BITS [Z]   one data frame of FILE (BITS 1, 2, 4 or 8);
#                                            Z=1: frames carry FILE gzipped when that is smaller
#
# ROWS is the number of *data* rows, one fewer than the terminal has.  The
# bottom line is left for the shell prompt and the echo of the next command,
# so neither can scroll the grid out from under the reader.  Auto-wrap is left
# disabled for the same reason: an over-long command overwrites the reserved
# line instead of scrolling the screen.
#   ag_px.sh stream FILE SEQ COLS ROWS BITS [Z]  every frame of FILE, one per keystroke:
#                                            n = next, q = stop, anything else = repaint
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

# 8-bit cells use all 256 xterm colours, each set (OSC 4) to a point of an
# 8 x 8 x 4 lattice: red and green in eight steps, blue in four. Out of the
# box xterm's 256 are not all distinct (0 and 16 are both black) and some sit
# only three levels apart (95,95,95 and 98,98,98); on the lattice every pair is
# at least 36 levels apart, which survives a desktop running at fewer bits per
# pixel. Every other frame, calibration and signal bar puts the defaults back
# first (OSC 104), so the 16-colour palette learned at calibration stays true.
# Calibration (cal8) proves all 256 are distinct on this desktop before 8-bit
# cells are used.
PAL8=$(awk 'BEGIN {
    for (i = 0; i < 256; i++) {
        r = int((int(i / 32) % 8) * 255 / 7 + 0.5)
        g = int((int(i / 4) % 8) * 255 / 7 + 0.5)
        b = (i % 4) * 85
        printf "\033]4;%d;rgb:%02x/%02x/%02x\007", i, r, g, b
    }
}')
PALRESET=$(printf '\033]104\007')
# Set once a stream has put the lattice in: setting all 256 colours makes the
# terminal repaint for each that changes, so it is done once per read, and an
# 8-bit read leaves the lattice in place for the next one. Whatever paints
# with the default colours puts them back first.
PAL_SET=0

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
    printf '%s' "$PALRESET"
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
    printf '%s' "$PALRESET"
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

# The 256 colours of 8-bit cells, row-major from the top left, one per cell.
ag_cal8() {
    cols=$1; rows=$2
    printf '%s' "$PAL8"
    awk -v cols="$cols" -v rows="$rows" -v esc="$ESC" '
    BEGIN {
        out = esc "[?25l" esc "[?7l" esc "[0m" esc "[2J"
        i = 0
        for (r = 0; r < rows; r++) {
            out = out esc "[" (r + 1) ";1H"
            for (c = 0; c < cols; c++) {
                if (i < 256) out = out esc "[48;5;" i "m "
                else         out = out esc "[0m "
                i++
            }
        }
        out = out esc "[" (rows + 1) ";1H" esc "[2K" esc "[0m"
        printf "%s", out
    }'
}

# ------------------------------------------------------------- data frames
# Byte $1 as a printf octal escape, e.g. 166 -> \246
_oct() { printf '\\%03o' "$1"; }

# With Z=1, FILE is gzipped (deterministic: no name, no time) into TMPD and the
# frames carry that instead, when it is smaller; frame version 2 says so, and
# the reader gunzips the joined payloads, whose own CRC then checks the whole.
ag_source() {
    file=$1; z=$2
    VER=1; SRC=$file
    if [ "$z" = 1 ] && [ -r "$file" ] && command -v gzip >/dev/null 2>&1; then
        mkdir -p "$TMPD" || return
        if gzip -n -c "$file" > "$TMPD/src.gz" 2>/dev/null; then
            if [ "$(wc -c < "$TMPD/src.gz")" -lt "$(wc -c < "$file")" ]; then
                VER=2; SRC=$TMPD/src.gz
            fi
        fi
    fi
}

ag_frame() {
    file=$1; seq=$2; idx=$3; cols=$4; rows=$5; bits=$6; ver=${7:-1}
    case "$bits" in 1|2|4|8) ;; *) ag_signal "ee01"; return ;; esac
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
    printf "$(_oct 166)$(_oct 28)$(_oct "$ver")$(_oct $((seq / 256 % 256)))$(_oct $((seq % 256)))$(_oct $((idx % 256)))$(_oct $((total % 256)))$(_oct $((plen / 256 % 256)))$(_oct $((plen % 256)))" > "$TMPD/body"
    cat "$TMPD/pay" >> "$TMPD/body"

    ck=$(cksum < "$TMPD/body" | awk '{print $1}')
    printf "$(_oct $((ck / 16777216 % 256)))$(_oct $((ck / 65536 % 256)))$(_oct $((ck / 256 % 256)))$(_oct $((ck % 256)))" > "$TMPD/frame"
    cat "$TMPD/body" >> "$TMPD/frame"

    if [ "$bits" = 8 ]; then
        [ "$PAL_SET" = 1 ] || printf '%s' "$PAL8"
    else
        printf '%s' "$PALRESET"
    fi
    od -An -v -tu1 < "$TMPD/frame" | awk -v cols="$cols" -v rows="$rows" \
        -v bits="$bits" -v esc="$ESC" '
    function bg(i) {
        if (bits == 8) return esc "[48;5;" i "m"
        return (i < 8) ? esc "[4" i "m" : esc "[10" (i - 8) "m"
    }
    { for (i = 1; i <= NF; i++) b[nb++] = $i + 0 }
    END {
        # palette indices that carry data, by symbol size
        if (bits == 8)      { n = 256; for (i = 0; i < 256; i++) P[i] = i }
        else if (bits == 4) { n = 16; for (i = 0; i < 16; i++) P[i] = i }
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

# ----------------------------------------------------------------- streaming
# Paint frame 0, then wait for one keystroke: n paints the next frame, q
# stops, anything else paints the same frame again. One typed command per
# read instead of one per frame: typing is most of the cost of a read. The
# terminal is put in raw mode (no echo, no line buffering) so a key needs no
# Enter and prints nothing; it is restored however the loop ends.
ag_stream() {
    seq=$2; cols=$3; rows=$4; bits=$5
    ag_source "$1" "${6:-0}"
    file=$SRC
    old=$(stty -g 2>/dev/null)
    trap 'stty "$old" 2>/dev/null; rm -rf "$TMPD" 2>/dev/null' EXIT INT TERM HUP
    stty -icanon -echo min 1 time 0 2>/dev/null
    idx=0
    total=1
    if [ "$bits" = 8 ]; then printf '%s' "$PAL8"; PAL_SET=1; fi
    while :; do
        ag_frame "$file" "$seq" "$idx" "$cols" "$rows" "$bits" "$VER"
        k=$(dd bs=1 count=1 2>/dev/null)
        case "$k" in
            n) idx=$((idx + 1)); [ "$idx" -lt "$total" ] || break ;;
            q) break ;;
            *) : ;;
        esac
    done
    stty "$old" 2>/dev/null
    # An 8-bit read leaves the lattice in: the next 8-bit read then changes
    # nothing when it sets it, and a 4-bit frame, a calibration frame or a
    # signal bar puts the default colours back before it paints.
    [ "$bits" = 8 ] || printf '%s' "$PALRESET"
}

# ------------------------------------------------------------------- main
cmd=${1:-}
case "$cmd" in
    cal)   ag_cal "${2:-80}" "${3:-24}" ;;
    cal8)  ag_cal8 "${2:-80}" "${3:-24}" ;;
    frame) ag_source "${2:-}" "${8:-0}"
           ag_frame "$SRC" "${3:-0}" "${4:-0}" "${5:-80}" "${6:-24}" "${7:-4}" "$VER" ;;
    stream) ag_stream "${2:-}" "${3:-0}" "${4:-80}" "${5:-24}" "${6:-4}" "${7:-0}" ;;
    size)
        if [ -r "${2:-}" ]; then
            ag_signal "$(wc -c < "$2" | tr -d ' ' | awk '{printf "%08x", $1}')"
        else
            ag_signal "ffffffff"
        fi ;;
    sig)   ag_signal "${2:-0}" ;;
    reset) printf '%s%s[?25h%s[?7h%s[0m%s[2J%s[H' "$PALRESET" "$ESC" "$ESC" "$ESC" "$ESC" "$ESC" ;;
    probe)
        sz=$(stty size 2>/dev/null || echo "24 80")
        ag_signal "$(echo "$sz" | awk '{printf "%04x%04x", $2, $1}')" ;;
    *)     ag_signal "ee00" ;;
esac
