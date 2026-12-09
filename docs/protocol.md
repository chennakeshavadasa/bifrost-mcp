# Wire protocols

Three protocols run over the one channel. All of them assume keystrokes can go
missing and that a screenshot can catch a window mid-repaint.

## 1. The SKILL call

The client types exactly one line into the CIW:

```
ag_rq("<token>" <adler_a> <adler_b> "<escaped expression>")
```

- **token** — 4 hex characters, fresh per call. It appears in the reply header,
  so an answer can be told apart from the previous one still on screen.
- **adler_a / adler_b** — the low and high halves of `zlib.adler32(expression)`.
  `agent.il` recomputes them with `ag_adler` before evaluating anything.
- **expression** — escaped as a SKILL string (`\` → `\\`, `"` → `\"`). The
  checksum covers the *unescaped* text, which is what `ag_rq` receives.

If the checksums disagree the expression is **reported and not evaluated**. This
matters more than it first appears: an expression that lost one character can
still be valid SKILL and mean something different. `ag_setParam(... "1.2u")`
missing its `.` is `12u`, which parses, runs, and silently sizes a device ten
times too wide.

`ag_adler` uses only addition and comparison — no modulo, no bit operations —
because SKILL's integer division and modulo behaviour has varied across
releases. Since `a < 65521` and the largest character code is 126, a single
conditional subtraction is provably enough. A test transliterates the SKILL and
checks it against `zlib` over several hundred strings.

Character codes come from `ag_ascii`, a constant string of ASCII 32–126, indexed
with `index()` and `strlen()`. `charToInt` is not available in every release.

### Several calls in one (agent.il 1.6.0)

Calls that do not depend on each other's answers (`skill_batch`'s, and the
parts of a long transaction plan where they fit) can go as one typed line:

```
ag_rqMany("<token>" <adler_a> <adler_b> list("<expression 1>" "<expression 2>" ...))
```

The checksum covers the expressions joined by newlines, which none of them
holds, so a character lost in any expression, or between two, refuses the
whole batch and **none of it runs** (`ERRCK`). Otherwise each expression is
evaluated in order as `ag_rq` evaluates one, journalled under the token
`<token>.1`, `<token>.2` and so on, and an error stays with its own call.
While they run nothing is written to the result file, so a reader waiting for
`<token>` cannot take one call's answer for the batch's. At the end one answer
with status `OK` carries each call's lines, each call's after a line of its
own:

```
<<AG v=1.6.0 tok=a1b2 st=OK page=1/1 lines=7 of=7>>
<<CALL 1/3 st=OK lines=1>>
3
<<CALL 2/3 st=ERR lines=2>>
SKILL error:
*Error* car: argument #1 should be a list
<<CALL 3/3 st=OK lines=1>>
"ab"
<<END tok=a1b2 page=1/1>>
```

- The client sends a batch only when an answer read exactly (the pixel
  channel) said `v=1.6.0` or later in its header, `typing.batch` is on, and
  `skill_selftest`'s **batch** check has not failed on this release. The
  first call of a session therefore goes alone.
- A batch carries at most 20 calls and is no longer than one typed call may
  be (`MAX_EXPR_CHARS` and 40 characters); `run_many` cuts a longer list into
  several, and a call that fits nowhere goes alone as `ag_rq`.
- `ag_page`, `ag_rq` and `ag_rqMany` cannot go in a batch: `ag_page` re-reads
  the last answer, which inside a batch is another call's.
- If the batch gets no answer, its first call ends in a timeout and the others
  in `[batch_answer_lost]`: they may have run, so nothing is typed again, and
  the calls after the batch are `[not_run]`.
- Over the SKILL relay the same line goes as one request (`docs/relay.md`).

Counting lines is what lets one answer carry many: a page's lines are taken
exactly as written, empty lines included, when their number matches the
header's `lines=`; an OCR read, which cannot be trusted to count, still drops
empty lines at the ends. How much a batch saves over a real VNC link has not
been measured yet.

## 2. The result file

`ag_emit` writes the current page to `/tmp/ag_out_$USER.txt`:

```
<<AG v=1.0.0 tok=a1b2 st=OK page=1/3 lines=40 of=95>>
I M1 pdk_lib/nmos_lvt w=1.2u l=150n nf=4 | D=outn G=inp S=tail B=VSS
...
<<END tok=a1b2 page=1/3>>
```

`st` is `OK`, `ERR` (SKILL raised), `ERRCK` (checksum mismatch), `ERRPOLICY`
(refused by the allowlist) or `DRYRUN`. The footer is what makes a half-written
file detectable: a reader that sees a header with no footer waits rather than
parsing a partial page.

Pages are 40 lines by default. `ag_page(n)` republishes page *n* — and sets the
"already emitted" flag, without which `ag_rq` would immediately overwrite the
page with its own return value.

## 3. The pixel channel

The exact read-back. `ag_px.sh` paints a grid of coloured character cells;
`colorchan.py` decodes them from the framebuffer.

### Why it is exact

vncdotool requests the RAW encoding, so pixels arrive byte-identical to what
the X server drew — no JPEG, no chroma subsampling. A cell is a solid block of
one colour, sampled at its centre over a 3×3 median, matched against a palette
*learned from this desktop*. Then a POSIX `cksum` over the frame proves the
whole thing.

The remote side computes that checksum with `cksum(1)` rather than in awk,
because awk has no portable bit operators and `cksum` is on every Unix.

### Frame layout

```
row 0        sync ramp: cell j carries symbol j mod 2^bits
col 0        clock track: alternates two symbols down the rows
rest         data cells, row-major
bottom line  NOT painted — reserved for the shell prompt
```

The sync row re-proves the palette and horizontal pitch on *every* frame, so a
moved, resized or re-fonted window is detected rather than silently mis-decoded.
Reserving the bottom line matters because the shell prints its prompt and echoes
the next command somewhere, and anywhere else would be on top of data. Auto-wrap
is disabled (`ESC[?7l`) so an over-long command overwrites that line instead of
scrolling the grid, and the cursor is hidden (`ESC[?25l`) so it cannot occupy a
data cell.

### Frame bytes

```
cksum32(4, big endian) || body
body = magic(2) ver(1) seq(2) index(1) total(1) length(2) || payload
```

`seq` is random per read, so a frame left over from the previous call is
rejected rather than returned. `index`/`total` make multi-frame transfers
self-describing: the client asks for frame 0 and learns from the header how many
there are.

Symbol sizes are 1, 2, 4 or 8 bits — the ones that divide a byte. Three bits
would straddle byte boundaries and need a bit-level packer in awk. Capacity on
a 200×51 grid is about 4.9 kB per frame at 4 bits and 9.9 kB at 8.

### 8-bit cells (channel v2)

xterm's 256 colours are not all distinct out of the box (0 and 16 are both
black, 9 and 196 both red) and some sit three levels apart (95,95,95 and
98,98,98). For 8-bit frames `ag_px.sh` sets all 256 (OSC 4) to an 8 × 8 × 4
lattice, red and green in eight steps and blue in four, so every pair is at
least 36 levels apart on some channel. An 8-bit read sets the lattice once,
before its first frame, and leaves it in place when it ends. Setting the 256
colours makes the terminal repaint for every one that changes, which cost about
0.7 s on the test rig when the defaults were put back after every read; left in
place, the next 8-bit read changes nothing when it sets them again. Every 4-bit
frame, the calibration frame and every signal bar reset the palette first (OSC
104), so the 16 colours learned at calibration stay true.

8-bit cells are proven, never assumed: after the normal calibration, `cal8`
paints the 256 colours one per cell, the reader samples them, and 8 bits are
possible only if the closest pair is at least `MIN_SEPARATION_8` apart
(squared distance 300). The lattice measures 1296 on a 24-bit desktop; xterm's
own defaults measure 27, so a terminal that ignored the palette sequences is
refused, and so is a desktop whose colour depth merges colours.

Possible is not the same as faster. An 8-bit frame holds twice the bytes of a
4-bit one, but its colour codes (`ESC[48;5;Nm` against `ESC[4Nm`) are twice as
long, so the terminal takes longer to paint it. So calibration then times it:
it streams the first frames of `/bin/sh` (read only; every Unix machine has
it, and its bytes change colour from cell to cell as real data does) at 4 and
at 8 bits, uncompressed, and measures the time from one decoded full frame to
the next. 8 bits is kept only if it moves data at least 1.25 times as fast
(`colorchan.choose_bits`); otherwise 4 bits, which also paints a one-frame read
a little sooner. On the test rig, where a screen capture costs almost nothing,
8 bits moves about 1.4 times as much; over a link where every capture is slow,
halving the frames counts for more. The calibration result records both times
and the reason. On repeated CRC failures a read steps down 8 → 4 → 2 → 1.

### Compression (frame version 2)

With `pixel_channel.compress` (the default), `ag_px.sh` gzips the file on the
server (`gzip -n`: no name, no time, so every frame of one read is cut from the
same bytes) and paints that instead, when it is smaller. Frame version 2 says
so; the reader joins the payloads and gunzips them, and gzip's CRC-32 then
checks the whole file on top of every frame's own `cksum`. Frames that mix
version 1 and 2 are refused, and a read with every frame must end the gzip
stream exactly. Netlists, logs and PSF text shrink several times.

### Streaming

Typing a command for every frame was most of the cost of a read (about 1.5 s
of a 1.65 s frame on the test rig). The command itself is a one-word shell
function (`agpxs FILE SEQ`) defined at calibration, so the grid's geometry is
not retyped with every read. Until 2026-12-06 a stray line reset the record of
that function as soon as it was defined, so every read typed the full
command; with the function in use a short read takes about 1 s on the rig. `ag_px.sh stream FILE SEQ COLS ROWS BITS Z`
paints frame 0 and waits for one keystroke, with the terminal in raw mode
(`stty -icanon -echo`, read with `dd bs=1 count=1`): `n` paints the next frame,
`q` stops, anything else repaints the same frame. So a read is one typed
command and one key per frame. A lost or doubled key, or a frame that will not
decode, ends the stream with `q`; the rest is read one command per frame as
before, and Ctrl-U then clears the shell's input line in case the stream never
started. The terminal mode is restored however the stream ends.

### Measured

On the test rig (Xvnc and xterm on the same machine, 200×51 cells), reading a
300 kB PSF-style table of random floating-point values:

| | seconds | bytes/s | frames |
|---|---|---|---|
| 4-bit, one command per frame (before) | 117.2 | 2,561 | 61 |
| 4-bit, compressed, streamed | 6.2 | 48,663 | 19 |
| 8-bit, compressed, streamed (calibration's choice on the rig) | 5.2 | 57,985 | 10 |

Every byte exact in all three (medians of three, from `benchmark/results/channels.json`,
2026-12-06). The fixed cost of a read (typing one command, the first frame) is
about 1 s, so small files gain less; incompressible data gains
from streaming and 8-bit cells only. Over a VPN the capture of each frame takes
longer, which narrows the gap per frame but leaves the typing saved.
`scripts/channel_bench.py` measures these on the rig; `--repo` points it at an
older checkout for the baseline.

### Signal bars

A smaller, self-locating variant used before any calibration exists:

```
[red][green][blue][white] [data cells...] [checksum cell] [magenta][magenta]
```

The reader scans every other row of a screenshot for that prefix, derives the
cell pitch from it, and samples forward. No geometry needs to be known, which is
what makes it usable during bootstrap — the first checksum of the session is
read exactly, rather than asking OCR to get 32 hex characters right.

The pitch is measured on the **green and blue** cells only. The red cell can
fuse with whatever was on screen to its left, and the white cell fuses with the
first data cell whenever that cell is also white — which, with sixteen data
colours, is one bar in sixteen. Measuring the two cells whose neighbours are
always a different colour is immune to both. (This was a real intermittent bug;
there is a regression test for all sixteen cases.)

## 4. File upload

No clipboard, so a file arrives by being typed:

1. `: > file.b64` — start a staging file.
2. For each chunk: `cat >> file.b64 << 'AGEOF'`, 40 lines of 76 base64
   characters, `AGEOF`.
3. Read back the staging file's checksum through a signal bar and compare it
   with the local checksum of what should be there.
4. On mismatch: `head -c <last good length>` to roll back, then retype that
   chunk only. A lost keystroke costs one chunk, not the file.
5. `base64 -d < file.b64 | gunzip > target && rm -f file.b64`.
6. Checksum the decoded file and compare with the original.

gzip first where available: `agent.il` is 26 kB of SKILL, 4.9 kB gzipped, which
is the difference between four minutes of typing and one.

A mangled `AGEOF` would leave the shell inside the heredoc, silently swallowing
every later command. That shows up as no signal bar arriving; the client sends
Ctrl-C, rolls back and retries. There is a test that eats a terminator on
purpose.
