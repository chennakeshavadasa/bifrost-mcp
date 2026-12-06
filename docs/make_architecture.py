"""Generate docs/architecture.svg -- Bifrost, as a standalone block diagram.

    python3 docs/make_architecture.py && \
        rsvg-convert -w 2652 docs/architecture.svg -o docs/architecture.png

Colours, border widths and text sizes are taken from the SPA AFE deck's own
artwork so the figure sits comfortably beside those slides, but this is a
diagram and not a slide: no title block, no footer, no deck furniture.

Every arrow is strictly horizontal or vertical. Diagonals across a block
diagram read as noise, and a long one crossing the middle of a figure is
almost always a sign that two boxes are in the wrong place.

Generated rather than hand-drawn, because the figure changes whenever the
architecture does. Before writing, it checks that no two boxes overlap, that
nothing falls off the canvas, and that no label is wider than the box it sits
in -- problems are printed, not left to be spotted in review.
"""

OUT = []
def add(s): OUT.append(s)

INK, SUB      = "#111111", "#555555"
PANEL_BG      = "#F7F7F7"
PANEL_ED      = "#AAAAAA"
RED           = "#D9272E"
ORANGE, ORANGE_FILL = "#B34700", "#FBE5D6"
BLUE,   BLUE_FILL   = "#005C99", "#E3EEF8"
GREEN,  GREEN_FILL  = "#0F7B5F", "#E1F2EA"
DARK                = "#2B3440"
SANS = "DejaVu Sans, Verdana, Helvetica, Arial, sans-serif"
BAD, BOXES = [], {}

M = 24
AX, AW = M, 300
BX, BW = AX + AW + 26, 296
CX, CW = BX + BW + 26, 630
PY_, PH = M, 500
LY, LH = PY_ + PH + 22, 104
W, H = CX + CW + M, LY + LH + M

def wof(s, size, bold=False):
    return (len(s) * (0.615 if bold else 0.565)
            + sum(1 for c in s if c.isupper() or c in "@#%MW") * 0.07) * size

FREE_TEXT = []

def text(x, y, s, size=13, fill=INK, anchor="start", weight="normal",
         style="", spacing=None, avail=None, where="", clear=False):
    if clear:
        # A caption that must not land on a box. Approximate its ink box and
        # check it later against everything that has been placed.
        w_ = wof(s, size, weight == "bold")
        left = {"start": x, "middle": x - w_ / 2, "end": x - w_}[anchor]
        FREE_TEXT.append((where or s, (left, y - size * 0.78, w_, size * 1.0)))
    if avail is not None and wof(s, size, weight == "bold") > avail:
        BAD.append(f"{where or s}: {wof(s, size, weight=='bold'):.0f} > {avail:.0f}px")
    ls = f' letter-spacing="{spacing}"' if spacing else ""
    st = f' font-style="{style}"' if style else ""
    add(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" '
        f'text-anchor="{anchor}" font-weight="{weight}" font-family="{SANS}"'
        f'{st}{ls}>{s.replace("&","&amp;").replace("<","&lt;")}</text>')

def rect(x, y, w, h, stroke, fill="#ffffff", sw=2.0, dash=None):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    add(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d}/>')

def panel(x, y, w, h, label):
    rect(x, y, w, h, PANEL_ED, PANEL_BG, 1.6, dash="7 5")
    text(x + 16, y + 27, label, 13, "#333333", weight="bold", spacing="0.6",
         avail=w - 32, where=label)

def place(name, x, y, w, h):
    BOXES[name] = (x, y, w, h)
    return x, y, w, h

def card(x, y, w, h, colour, fill, title, sub=None, sub2=None, ts=18):
    rect(x, y, w, h, colour, fill)
    lines = 1 + (1 if sub else 0) + (1 if sub2 else 0)
    cy = y + h / 2 - (lines - 1) * 10 + 6
    text(x + w / 2, cy, title, ts, INK, "middle", "bold", avail=w - 18,
         where=title)
    if sub:
        text(x + w / 2, cy + 21, sub, 13, SUB, "middle", avail=w - 16, where=sub)
    if sub2:
        text(x + w / 2, cy + 39, sub2, 12, SUB, "middle", style="italic",
             avail=w - 16, where=sub2)

def listbox(x, y, w, h, title, items, bar=ORANGE):
    rect(x, y, w, h, "#C8CCD0", "#FFFFFF", 1.6)
    add(f'<rect x="{x:.1f}" y="{y:.1f}" width="9" height="{h:.1f}" fill="{bar}"/>')
    text(x + 24, y + 29, title, 15, INK, weight="bold", avail=w - 40, where=title)
    for i, it in enumerate(items):
        text(x + 26, y + 53 + i * 20, "• " + it, 12, "#222222",
             avail=w - 42, where=it)

def badge(cx, cy, label, colour):
    add(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="12" fill="#FFFFFF" '
        f'stroke="{colour}" stroke-width="2"/>')
    text(cx, cy + 5, label, 13, colour, "middle", "bold")

def arrow(x1, y1, x2, y2, colour=INK, marker="a", sw=2.6):
    if abs(x1 - x2) > 0.6 and abs(y1 - y2) > 0.6:
        BAD.append(f"diagonal arrow ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f})")
    if abs(x1 - x2) + abs(y1 - y2) < 16:
        BAD.append(f"arrow too short at ({x1:.0f},{y1:.0f})")
    add(f'<path d="M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}" stroke="{colour}" '
        f'stroke-width="{sw}" fill="none" marker-end="url(#{marker})"/>')

def vjoin(a, b, x=None, colour=None, marker="a", gap=8):
    ax_, ay, aw_, ah = BOXES[a]
    bx_, by, bw_, bh = BOXES[b]
    if x is None:
        x = ax_ + aw_ / 2
    if ay < by:
        arrow(x, ay + ah + gap, x, by - gap, colour or INK, marker)
    else:
        arrow(x, ay - gap, x, by + bh + gap, colour or INK, marker)

def hjoin(a, b, y=None, colour=None, marker="a", gap=8):
    ax_, ay, aw_, ah = BOXES[a]
    bx_, by, bw_, bh = BOXES[b]
    if y is None:
        y = ay + ah / 2
    if bx_ > ax_:
        arrow(ax_ + aw_ + gap, y, bx_ - gap, y, colour or INK, marker)
    else:
        arrow(ax_ - gap, y, bx_ + bw_ + gap, y, colour or INK, marker)

add(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" '
    f'width="{W}" height="{H}">')
add('<defs>')
for n, c in (("a", INK), ("ao", ORANGE), ("ab", BLUE), ("ag", GREEN)):
    add(f'<marker id="{n}" viewBox="0 0 10 10" refX="8" refY="5" '
        f'markerWidth="6.4" markerHeight="6.4" orient="auto-start-reverse">'
        f'<path d="M 0 0.6 L 10 5 L 0 9.4 z" fill="{c}"/></marker>')
add('</defs>')
add(f'<rect width="{W}" height="{H}" fill="#FFFFFF"/>')

panel(AX, PY_, AW, PH, "YOUR MACHINE")
panel(BX, PY_, BW, PH, "THE CHANNEL")
panel(CX, PY_, CW, PH, "EDA DESIGN SERVER")

# ----------------------------------------------------------- your machine
ax, aw = AX + 18, AW - 36
card(*place("client", ax, PY_ + 42, aw, 60), ORANGE, ORANGE_FILL,
     "Claude Code", "or any MCP client")
card(*place("mcp", ax, PY_ + 142, aw, 60), ORANGE, ORANGE_FILL,
     "bifrost-mcp", "144 tools, one server")
listbox(*place("adds", ax, PY_ + 242, aw, 148), "What it adds", [
    "topology options, ranked",
    "schematic review, with reasons",
    "gm/ID sizing from your models",
    "transactions, with rollback",
    "verification ledger and audit",
])
card(*place("boundary", ax, PY_ + 432, aw, 54), GREEN, GREEN_FILL,
     "PDK boundary", "consulted on every read", ts=17)
vjoin("client", "mcp")
vjoin("mcp", "adds")
vjoin("adds", "boundary")

# ------------------------------------------------------------- the channel
bx, bw = BX + 18, BW - 36
CHANNELS = [
    ("fs", "Shared filesystem", "read · write",
     "a mount you already have", "1"),
    ("ssh", "SSH · SFTP", "exec · read · write", "~20 MB/s", "2"),
    ("tcp", "TCP relay", "exec · read · write · SKILL",
     "TLS; only when you ask", "3"),
    ("clip", "Clipboard", "read, byte-exact", "RFB server cut text", "4"),
    ("vnc", "VNC pixel channel", "exec · read · write",
     "~50 kB/s on text, needs nothing", "5"),
]
SRV_L = CX + 20
CY, CHH, CGAP = PY_ + 44, 68, 14
for i, (key, name, caps, note, rank) in enumerate(CHANNELS):
    y = CY + i * (CHH + CGAP)
    card(*place(key, bx, y, bw, CHH), BLUE, BLUE_FILL, name, caps, note, ts=17)
    badge(bx + bw, y, rank, BLUE)
    mid = y + CHH / 2
    arrow(ax + aw + 8, mid, bx - 8, mid, BLUE, "ab")
    arrow(bx + bw + 8, mid, SRV_L - 8, mid, BLUE, "ab")

text(BX + BW / 2, PY_ + PH - 40, "measured, never assumed", 13, RED, "middle",
     "bold", avail=BW - 26, where="measured", clear=True)
text(BX + BW / 2, PY_ + PH - 20,
     "a nonce is copied, and must return exactly", 11.5, RED, "middle",
     style="italic", avail=BW - 18, where="probe note", clear=True)

# ------------------------------------------------------------ the server
c1x, c1w = SRV_L, 290
c2x, c2w = CX + 352, 258
card(*place("xterm", c1x, PY_ + 42, c1w, 74), GREEN, GREEN_FILL, "xterm",
     "ag_px.sh · remote shell", "nothing installed", ts=17)
card(*place("ciw", c2x, PY_ + 42, c2w, 74), GREEN, GREEN_FILL, "Virtuoso CIW",
     "agent.il, 59 procedures", ts=17)
card(*place("px", c1x, PY_ + 158, c1w, 74), GREEN, GREEN_FILL, "AGENT_PX",
     "bytes as coloured cells", "CRC-verified", ts=17)
card(*place("files", c2x, PY_ + 158, c2w, 74), GREEN, GREEN_FILL, "Files",
     "netlists · OCEAN · tables", ts=17)
pw = (c2x + c2w) - c1x
card(*place("sim", c1x, PY_ + 274, pw, 64), GREEN, GREEN_FILL,
     "Spectre · Calibre · Maestro",
     "Maestro runs it and collects the results", ts=17)
listbox(*place("pdk", c1x, PY_ + 376, pw, 86),
        "PDK   ·   models, rule decks, PCells, CDF", [], bar=DARK)
text(c1x + 26, PY_ + 422,
     "attached by path and read by the simulator, never opened here",
     13, GREEN, style="italic", avail=pw - 48, where="pdk rule")
text(c1x + 26, PY_ + 446,
     "enforced on every channel, not only the slow one", 11.5, SUB,
     style="italic", avail=pw - 48, where="pdk note")

hjoin("xterm", "ciw")
hjoin("files", "px")
vjoin("ciw", "files")
vjoin("files", "sim", x=c2x + c2w / 2 - 60)
vjoin("sim", "files", x=c2x + c2w / 2 + 60)
# The PDK is attached, not queried: the models go into the simulator and the
# results come out of Maestro. An arrow back from the PDK would say it
# produces something, which it does not.
vjoin("pdk", "sim", x=c1x + pw / 2, colour=ORANGE, marker="ao")
text(c1x + pw / 2 + 14, PY_ + 364, "models, attached by path", 12, SUB,
     where="attach", clear=True)

text(CX + CW / 2, PY_ + PH - 20,
     "stock RHEL box · xterm, bash, coreutils · nothing to install",
     12, SUB, "middle", style="italic", avail=CW - 40, where="server note")

# ------------------------------------------------------------ legend strip
panel(AX, LY, CX + CW - AX, LH, "THE SAME ON EVERY CHANNEL")
lx = AX + 18
for label, col, fill in (("your machine", ORANGE, ORANGE_FILL),
                         ("a channel", BLUE, BLUE_FILL),
                         ("the EDA server", GREEN, GREEN_FILL),
                         ("the PDK", DARK, "#FFFFFF")):
    rect(lx, LY + 38, 16, 14, col, fill, 2)
    text(lx + 24, LY + 50, label, 12.5, "#222222")
    lx += 24 + wof(label, 12.5) + 30

GUARANTEES = [
    ("writes verified", "read back and compared, on every channel"),
    ("reads bounded", "the PDK boundary runs before any read"),
    ("stop and rate limit", "apply first, whatever is carrying it"),
    ("results traceable", "every read names the transport behind it"),
]
gw = (CX + CW - AX - 36 - 3 * 14) / 4
for i, (head, body_) in enumerate(GUARANTEES):
    x = AX + 18 + i * (gw + 14)
    rect(x, LY + 60, gw, 34, "#C8CCD0", "#FFFFFF", 1.6)
    text(x + 14, LY + 76, head, 13, INK, weight="bold", avail=gw - 26,
         where=head)
    text(x + 14, LY + 90, body_, 11, SUB, avail=gw - 24, where=body_)

# --------------------------------------------------- checks before writing
def overlaps(a, b, pad=6):
    ax1, ay1, aw_, ah_ = a
    bx1, by1, bw_, bh_ = b
    return (ax1 < bx1 + bw_ + pad and bx1 < ax1 + aw_ + pad
            and ay1 < by1 + bh_ + pad and by1 < ay1 + ah_ + pad)

names = list(BOXES)
for i, n1 in enumerate(names):
    for n2 in names[i + 1:]:
        if overlaps(BOXES[n1], BOXES[n2]):
            BAD.append(f"boxes overlap: {n1} and {n2}")
for label, box in FREE_TEXT:
    for n, b in BOXES.items():
        if overlaps(box, b, pad=0):
            BAD.append(f"caption {label!r} lands on {n}")

for n, (bx_, by_, bw_, bh_) in BOXES.items():
    if bx_ < 0 or by_ < 0 or bx_ + bw_ > W or by_ + bh_ > H:
        BAD.append(f"{n} falls outside the canvas")

add('</svg>')
open("docs/architecture.svg", "w").write("\n".join(OUT) + "\n")
print(f"canvas {W}x{H}")
print("PROBLEMS:\n  " + "\n  ".join(BAD) if BAD else "clean: no overlaps, "
      "no diagonals, no stub arrows, no overflowing labels")
