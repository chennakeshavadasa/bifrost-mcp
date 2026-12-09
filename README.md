# Bifrost

**The rainbow bridge to Cadence Virtuoso.**

Website and documentation: **[nithinpuru.com/bifrost](https://nithinpuru.com/bifrost/)**

Named for the bridge between worlds, because the mechanism is one: on a
locked-down EDA desktop the only way out is the screen, so Bifrost paints
bytes as **coloured cells** and reads them back out of the framebuffer,
CRC-checked, byte for byte. A bridge made of colour, between two machines
that have no other way to speak.

That is the floor it is built on, not the limit. Where a site allows more —
a filesystem both machines already mount, SSH, a TCP port, the clipboard —
Bifrost finds it, uses it, and runs thousands of times faster with identical guarantees.

---

**Most tools give an agent *access* to Virtuoso. This one tries to give it
*judgement*.**

It does two things no other open bridge does:

1. **It reads a schematic as a circuit, not a device list.** Differential
   pairs, current mirrors and their ratios, cascodes, bias nets — recognised
   locally from an exact netlist, then reviewed for the mistakes that cost
   silicon. It will tell you that M1 and M2 have the same total width but
   different finger counts, which is invisible in a parameter dump and fatal
   for matching.
2. **It cannot leave a design half-edited.** Changes are grouped into
   transactions that snapshot first, verify every write against a readback,
   and roll the whole set back if any one of them fails to land.

And it does both over a channel that should not be able to support them: a
**TigerVNC desktop over a corporate VPN** — no SSH, no file transfer, no
clipboard. Keystrokes and mouse events go in. Screen pixels come out.

That is the floor, not the ceiling. Where a site allows more — a shared
filesystem both machines already mount, SSH, the TCP relay where SSH is
closed (only when you ask), or the VNC clipboard — the same tool uses it and runs thousands of times faster, with identical guarantees.
Which channels exist is measured, never assumed.

Reads are kept as well: the schematic mirror answers a read of a cell or
instance it already holds from the laptop, and checks its copy against
Virtuoso with one short call when the copy is more than a few seconds old or
a tool that could change a design has run. Where the self-test has confirmed
it on the release, a change stamp (the view's file sizes and times, and the
unsaved-changes flag) answers that check without reading the cell in
Virtuoso. [The schematic mirror](docs/mirror.md).

![architecture](docs/readme-architecture.png)

The capabilities and the guarantees are identical on every channel — writes
verified by reading them back, the PDK boundary before any read, the stop
flag, and a result that names the transport that produced it. Only the speed
differs. (The rate limit guards the shared desktop alone, against a runaway
loop: it counts VNC typing and clicks, and `safety.actions_per_minute = 0`
turns it off.) [How it works](docs/concepts.md).

It also turns out that channel is enough for a **real shell**. `shell_run`
executes a command on the EDA box and returns stdout, stderr and the exit
status byte-exact — so SOS check-in and check-out, GDS streaming, log
inspection and running your existing scripts are all one tool away, with no
SSH involved:

```
shell_run("sos status -r ota_2stage")
shell_run("grep -c ERROR /proj/run/sim.log")
shell_capture("strmout -templateFile strmout.il", "/tmp/gds.log", confirm=true)
```

## A note from the author: closed tools, closed PDKs

This project exists because of a constraint that deserves to be stated
openly.

Commercial EDA is concentrated in a few vendors, chiefly Cadence and Synopsys.
Their tools are licensed per seat, their databases and result formats are
largely proprietary, and in many companies designers reach them only through
a remote desktop. Foundry process design kits add a second constraint: device
models, design rules and even device names are covered by non-disclosure
agreements, so the kit cannot leave the company's servers and, in practice,
cannot be used with modern AI tools.

The cost of this is significant. Routine tasks that an AI agent completes in
seconds on an open-source flow, such as writing a testbench, sweeping a device
size, checking every transistor's operating region or reading back a result,
can take a designer an hour or more by hand in a commercial environment. Much
of this repository is a workaround for that: it types SKILL into a VNC window
and reads the results back as coloured pixels, because no more direct channel
is available.

In my view, much of this is a commercial choice rather than a technical
necessity. Closed formats, per-seat licensing and restrictive PDK terms
protect existing business models, but they also slow down every designer who
works within them and keep the wider field from tools that could make analog
design faster, less expensive and accessible to many more people.

The open-source community shows what the alternative looks like. Open PDKs
(SKY130, GF180, IHP SG13G2) and open tools (ngspice, Xyce, Xschem, Magic,
KLayout, netgen, OpenROAD) keep the netlist, the models and the results in
plain files that any script or agent can use directly. They are not yet at the
leading edge, but they demonstrate that openness, more than engineering
effort, is what makes design automation possible. I hope EDA vendors and
foundries will open their formats, interfaces and kits to the same kind of
automation, so their customers can benefit from it too.
[docs/ngspice-backend.md](docs/ngspice-backend.md) sketches where this project
goes next on an open flow.

*Nithin Purushothama*

## Why not just click things?

Because clicking a schematic editor through a laggy VNC link is slow, fragile
and unverifiable. Instead the agent **types SKILL into the CIW** and reads
results back from a text file that a terminal window displays.

That leaves one hard problem: reading pixels reliably. OCR is not good enough —
a tesseract run that reads `l=150n` as `1=15Bn` would have an agent writing the
wrong channel length into a transistor, and nothing downstream would notice.

So this project does not rely on OCR for data. The remote side **paints bytes
as coloured terminal cells**, four bits per character cell, and the client
decodes them from the framebuffer with a POSIX `cksum` on every frame. vncdotool
requests the RAW encoding, so pixels arrive losslessly and the decode is
byte-exact. About 5 kB per screenshot on a 200×51 grid.

OCR is still there, as a clearly-labelled convenience channel. Every result says
which one it came from.

## Safety

The designer is watching: the VNC session is shared, so their own viewer stays
connected and they see every keystroke live. On top of that:

- Writes are refused outside an allowlisted scratch library (`agent_scratch` by
  default). `copy_cell` brings a cell in; the designer merges the result back.
- **Every write is read back and compared.** A CDF callback that clamps or
  overrides your value is reported as `MISMATCH`, not as success.
- **`verify_ciw` proves the window is really the CIW** before anything is
  loaded into it, with a probe that is harmless wherever it lands.
- Mutating tools require `confirm=true`.
- `set_dry_run(true)` makes every write report what it would have done.
- `stop()` halts typing immediately and releases every modifier.
- **Nothing deletes anything.** `skill/agent.il` contains no `ddDeleteObj`,
  `dbDeleteObject` or `deleteCellView` — and a test fails the build if one
  appears. The server refuses to type one too.
- Cellviews opened for reading are deliberately never closed, because the
  designer may have the same cellview open in a window.
- The VNC password is read from `$VNC_PASSWORD` and never written to disk.

> **Before you point this at a cloud model**: screen content from an EDA machine
> may contain PDK and design data under NDA. Read [SECURITY.md](SECURITY.md),
> and check what your employer's policy actually says. The model backend is
> deliberately left to you; nothing here requires any particular vendor.

## Documentation

| | |
|---|---|
| **[Getting started](docs/getting-started.md)** | A first session, end to end, and what to do when a step misbehaves. |
| **[Any agent, any model](docs/any-agent.md)** | Claude Code, Gemini CLI, Codex or any other MCP client, with whatever model you use. |
| **[Concepts](docs/concepts.md)** | Why it is shaped this way — every odd decision traced to the constraint or failure that caused it. |
| [Tool reference](docs/tools.md) | All 150 tools, grouped. Generated from the live registry. |
| [Configuration](docs/configuration.md) | Every setting and default. Generated from the code. |
| [All documentation](docs/README.md) | Architecture, protocol, calibration, troubleshooting, the design flow. |
| [Backlog](BACKLOG.md) | Every request made, with its status — including what was agreed and not yet built. |

## Install

```bash
git clone https://github.com/chennakeshavadasa/bifrost-mcp
cd bifrost-mcp
pip install ./server                     # add [ocr] for the tesseract fallback

bifrost doctor                      # are the dependencies present?
bifrost check                       # does the SKILL still parse?

claude mcp add bifrost -- bifrost-mcp   # Claude Code
gemini extensions install ./gemini      # Gemini CLI: the same skills and commands
export VNC_PASSWORD='...'                # never goes in a config file
```

Bifrost works with any MCP client and any model, cloud or local: Codex and
other clients are in [docs/any-agent.md](docs/any-agent.md).

Or install the Claude Code plugin in `plugin/`, which registers the server and
carries the operating procedure as 8 skills — connection and safety,
transports, schematic review, sizing, testbenches, verification,
regression, migration — with 17
`/bf-*` commands as the way
in: `/bf-setup`, `/bf-topology`, `/bf-review`, `/bf-gmid`, `/bf-size`,
`/bf-bench`, `/bf-corners`, `/bf-verify`, `/bf-drc`, `/bf-maestro`,
`/bf-optimise`, `/bf-high-sigma`, `/bf-regress`, `/bf-selftest`, `/bf-transport`,
`/bf-audit`, `/bf-status`.

Nothing needs installing on the EDA server. `agent.il` and `ag_px.sh` are typed
onto it through the VNC connection, in base64, and checksum-verified.

## First run

Ask the agent to set itself up, or drive it yourself. `status()` always names
the next step.

```
vnc_connect                        → attach (shared; the designer stays connected)
vnc_screenshot                     → look at the desktop
set_point("terminal", x, y)        → inside any xterm
terminal_prepare                   → known shell, inventory of remote utilities
skill_bootstrap                    → types ag_px.sh and agent.il onto the box
locate_pixel_window                → finds AGENT_PX automatically
calibrate_pixel_channel            → learns cell pitch and palette
set_point("ciw_input", x, y)       → the CIW command line
load_skill                         → first thing that touches Virtuoso
skill_run("ag_ping()")             → confirms the whole loop
```

## The flow it implements

![design flow](docs/readme-design-flow.png)

Design down from a spec, verify up from the devices, and debug after *every*
check rather than only at the end. [docs/design-flow.md](docs/design-flow.md)
walks through it with the tool that implements each step, from topology
options and generated testbenches (gain, bandwidth, margins, slew, settling,
THD, noise, PSRR and CMRR) or the designer's own Maestro setup, gm/ID tables
characterised on the designer's own models, PVT corners, Monte Carlo yield,
DRC and LVS with the designer's Calibre deck, and integration against the
system model, with a ledger of which tier each block has passed, and a fenced
optimiser for final fine-tuning.

## The part that is actually new

Reading the netlist is table stakes. This is what happens next:

```
analyse_circuit("demo_lib", "ota_5t")
→ "5 devices, 1 differential pair, 1 current mirror (1 output branch)
   — looks like an amplifier: a differential input pair with mirrored loads"
  differential_pairs: [{devices: [M1, M2], tail_net: tail, matched: false,
                        mismatched_parameters: ["nf: M1=4 vs M2=2"]}]
  current_mirrors:    [{reference: M3, outputs: [M4], ratios: {M4: 1.0}}]
```

```
review_schematic("demo_lib", "ota_5t")
→ [HIGH]   differential pair M1/M2 is not matched: w: M1=1.2u vs M2=2.4u; nf: 4 vs 2
           "the total widths are equal, so a plain parameter dump looks correct —
            the devices differ only in how that width is split into fingers"
  [HIGH]   mirror M3 -> M4 achieves its 1.3x ratio with a different finger width
           "a mirror matches well when every branch is built from identical unit
            devices and the ratio comes from the number of them"
  [MEDIUM] M1 is a differential pair at l=150n, at or near the shortest length
           "short channels give poor gds, match worse, and have more flicker noise"
```

None of that costs a round trip. It is computed on the laptop from a netlist
that arrived byte-exact, which is the only reason it is affordable over a link
this slow.

Then changes go in as a transaction, which either lands completely or not at
all:

```
tx_begin("size", "agent_scratch", "ota_5t")   → snapshots every device
tx_stage("size", "M1", "l", "600n")
tx_stage("size", "M2", "l", "600n")
tx_diff("size")                               → before/after table to show a human
tx_commit("size", confirm=true)
```

With agent.il 1.5.0 the commit is one call: Virtuoso refuses the plan,
writing nothing, if a value changed since `tx_begin` or the cell has unsaved
edits; otherwise it sets every value, reads every one back, and saves once.
If M2's value does not take, M1 is put back in the same call. Half a
differential pair resized is worse than none of it, so a plan that would
leave a matched pair mismatched is refused unless that is meant. On the
benchmark's stand-in Virtuoso, 50 changes over a 20 ms round trip committed
in 27.7 ms in one call, against 2,325 ms and 101 round trips a change at a
time ([benchmark](benchmark/REPORT.md), section 8). [Transactions](docs/transactions.md).

And the loop closes on measurement rather than on `schCheck`:

```
run_ocean("~/sweep.ocn", confirm=true)
measure_ac("~/sim/ac.psf", "out", label="after")
compare_measurements("before", "after")
→ "1 metric(s) improved, 1 regressed"
  dc_gain_db 55.0 → 65.0 better | phase_margin_deg 70.0 → 55.0 worse
```

A long loop can be handed over whole, as a mission:

```
mission_start("ota_power", "ota_tb_ideal", analyses, measures, variables,
              spec, block="agent_scratch/ota", budget={"sims": 60}, confirm=true)
mission_status("ota_power", wait_s=600)   → a checkpoint's question, or the proposal
```

The server runs every round itself (writes the script, starts it, follows
the log, reads the table), which by hand is two or three tool calls a round.
It stops to ask when the budget is spent before the spec is met, when rounds
stop giving numbers or when a licence wait runs long, and it ends in a
proposal that nothing has written to the design. [Missions](docs/missions.md).

## How a call works

Every action is one typed call carrying its own checksum:

```
ag_rq("a1b2" 2979 54051 "ag_getSch(\"demo_lib\" \"ota_2stage\")")
      └ token  └ Adler-32 halves    └ the expression
```

`agent.il` recomputes the Adler-32 before evaluating anything. A keystroke lost
in transit means the expression is **reported, not evaluated** — because an
expression that lost a character can still be valid SKILL and mean something
else entirely. The token tells a reply apart from the previous answer.

The same paranoia runs the other way: file uploads are checksummed chunk by
chunk, rolled back and retyped on any mismatch, and verified again after
decoding.

[docs/protocol.md](docs/protocol.md) has the wire formats.

## What's here

| Path | |
|---|---|
| `server/` | the Python MCP server (`bifrost-mcp`) |
| `skill/agent.il` | the SKILL helper library, typed onto the EDA box |
| `skill/ag_px.sh` | POSIX sh that paints bytes as coloured cells |
| `plugin/` | Claude Code plugin: MCP registration, 8 skills, 17 commands |
| `gemini/` | the same plugin as a Gemini CLI extension, generated by `scripts/make_gemini.py` |
| `docs/` | architecture, protocol, calibration, troubleshooting, manual checks |
| `tests/` | 1,300+ unit tests, plus 30 integration tests against a real Xvnc |

## Tests

```bash
pip install ./server[dev]
python -m pytest tests -q                       # 841 tests, no X server needed

tests/integration/rig.sh start                  # needs tigervnc + xterm
BIFROST_RIG=1 python -m pytest tests/integration -v
tests/integration/rig.sh stop
```

The unit tests render frames in pure Python, so the codec, the geometry
detection and the whole upload state machine — including dropped-keystroke
fault injection and heredoc recovery — run in CI with no display.

SKILL cannot be executed outside Virtuoso, so `agent.il` is covered by static
checks (balanced delimiters, ASCII-only, no destructive calls, no `name (`
spacing that SKILL would misparse), by a Python transliteration of its checksum
arithmetic tested against `zlib`, and by
[docs/manual-test-checklist.md](docs/manual-test-checklist.md) — the list to
work through the first time you point this at a real machine.

## Prior art, and when to use something else

**If you have SSH or a TCP socket to the machine running Virtuoso, you probably
want [`virtuoso-bridge-lite`](https://github.com/Arcadia-1/virtuoso-bridge-lite)
instead of this.** It is a far broader tool, it is MIT-licensed, and it is the
most serious open attempt at agent-native Virtuoso control that we know of.

| | bifrost-mcp | virtuoso-bridge-lite | skillbridge |
|---|---|---|---|
| Transport | VNC as the floor (keys in, pixels out); SSH, a shared filesystem or the clipboard where a site allows them; a TCP relay with a pinned certificate where SSH is closed, only on request | TCP + SSH tunnel, jump hosts, multi-profile | local IPC socket |
| Works with no SSH / no file copy | **yes** | no | no |
| Remote shell | **yes — exact stdout, stderr, exit code** | yes, over SSH | no |
| Scope | schematic, hierarchy, layout, symbol, OCEAN, **anything that is a shell command** | schematic, layout, Maestro, Spectre + PSF, SOS check-in/out, GDS | general SKILL RPC |
| Machine profiles | yes | yes | — |
| CLI | yes | yes | — |
| Speed, measured ([benchmark](benchmark/REPORT.md); loopback / 20 ms round trip) | over SSH: a command 2.9 / 45 ms, 1 MB down 47 / 177 ms, a checked 100 kB upload 3.8 / 194 ms; SKILL goes through the CIW, not SSH. VNC alone, on a loopback rig: exact reads up to 41 kB/s | over SSH: a command 9.6 / 70 ms, 1 MB down 15 / 290 ms, an unchecked 100 kB upload 22 / 80 ms | carries SKILL only; SKILL calls are not compared, because Bifrost does not send SKILL over SSH |
| Agent skills shipped | 8 skills + 17 commands | 4 (virtuoso, spectre, netlist, optimizer) | none |
| Read integrity | CRC-checked pixels, byte-exact | native, the transport is reliable | native |
| **Circuit recognition** | **pairs, mirrors, ratios, cascodes** | device list | device list |
| **Automated design review** | **ranked findings with reasons** | — | — |
| **All-or-nothing edits** | **snapshot, verify, auto-rollback** | dry-run on SOS ops | — |
| **Measurement-gated loop** | **PSF measure, spec check, before/after** | PSF parsing | — |
| **Operating-point verification** | **regions, gm/ID vs plan, H4 rules** | — | — |
| **Run health checks** | **converged? settled? before any number** | — | — |
| **Sizing proposals** | **goal in, executable changes + trade-off out** | — | — |
| **Reviewable audit + replay script** | **yes, with digest** | command log | — |

The honest summary: **their tool has far more of Virtuoso wired up, and if you
can open a socket you should use it for that.** Where this project goes further
is above the transport — circuit recognition, design review, transactional
edits and a measurement-gated loop are all things an agent needs whatever
channel it is talking over, and nobody else ships them. The transport here
exists for the one case where a socket is not available — a TigerVNC
desktop over a VPN, with SSH, file transfer and the clipboard all closed off,
which is a common state of affairs inside locked-down foundry environments.
Everything unusual here (typing SKILL a character at a time, checksumming each
expression, decoding bytes out of coloured terminal cells) is a consequence of
that single constraint, not a claim to be a better design in general.

Ideas taken from `virtuoso-bridge-lite`, with thanks:

- **Readback verification after a write.** Their `import_manifest` "never
  guesses"; it audits and reads back. `set_param` here now re-reads the value it
  set and compares, and says `verified` or `MISMATCH` rather than trusting that
  the assignment did what it said.
- **Refusing to act on an unidentified window.** Their `bootstrap` will not run
  against a window it has not confirmed is a CIW. `verify_ciw` does the same
  here, which matters more over VNC, where the only evidence about a window is
  what it looks like.
- **Reporting blocking modals separately** from ordinary failures, instead of
  letting a dialog look like a slow machine.

`skillbridge` ([unihd-cag](https://github.com/unihd-cag/skillbridge)) is the
underlying IPC bridge both `virtuoso-skill-mcp` and `virtuoso-schematic-mcp`
build on, and is worth knowing about on its own.

If you use `virtuoso-bridge` in academic work, its authors ask that you cite:

```text
@article{zhang2025virtuosobridge,
  title   = {Virtuoso-Bridge: An Agent-Native Bridge for Remote Analog and
             Mixed-Signal Design Automation},
  author  = {Zhang, Zhishuai and Li, Xintian and Sun, Nan and Jie, Lu},
  year    = {2025}
}
```

## Status and limitations

Beta. The VNC transport, the exact pixel channel and the upload path are tested
end to end against a real VNC server. The SKILL layer is written carefully and
checked statically, but **has not yet been run against a real Virtuoso**. Work
through `docs/manual-test-checklist.md` on your site's version before relying on
it. `dbCopyCellView`'s argument order in particular has varied between releases
(checklist item 7), and `get_hierarchy` is the read most likely to need a fix
(item 7b). The generated testbenches and OCEAN scripts are in the same state:
the analogLib parameter names (7d), OCEAN's Monte Carlo commands (7e) and the
calculator functions behind the step-response, distortion and noise measures
(7g), the netlist-driven gm/ID sweep (7h), the Calibre control file and
report formats (7i) and the Maestro SKILL API (7j) are the parts most likely
to differ.

Throughput is what you would expect from typing: roughly 2 minutes to bootstrap
`agent.il` the first time (seconds after that, since an identical copy on the
box is kept, and uploads learn how fast the link can take keystrokes), about a
second per SKILL call, and ~5 kB per exact read. It is a
control channel, not a data pipe. Pull large results out as files and read them
a page at a time.

## Licence

Copyright 2026 Nithin Purushothama. Apache-2.0. See [LICENSE](LICENSE).
