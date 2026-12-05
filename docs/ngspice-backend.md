# An ngspice back end: a sketch

Status: a plan, not code. Written 2026-12-04, when the VNC transport was put on
hold until it has been validated on a real Virtuoso (see `HANDOFF.md`).

## Why

Over VNC the agent reaches Virtuoso through a keyhole: about a second per
SKILL call, a couple of minutes to bootstrap, every byte typed and read back
as pixels. With an open-source flow the agent has the netlist, the simulator
and the results as plain files, at full speed. The design method this
repository built (recognise the circuit, review it, check the operating point,
build testbenches in tiers, run corners and Monte Carlo, keep a ledger of what
has been verified) does not depend on the transport. Most of it is plain
Python that already runs without Virtuoso.

The first target is **ngspice with the SKY130 PDK**, because the PUF-keyed
DSM project already runs that combination end to end (batch ngspice, SKY130
models, mismatch Monte Carlo, one process pinned per core). GF180 and IHP
SG13G2 later, by profile.

What it is not: a substitute for the designer's commercial process. Numbers
from an open PDK do not transfer to it; the method does.

Why this matters beyond speed: see the author's note on closed tools and
closed PDKs in the [README](../README.md#a-note-from-the-author-closed-tools-closed-pdks).

## What carries over unchanged

These modules import nothing from the VNC side. Roughly 4,000 of the 11,400
lines.

| Module | What it does | What it needs as input |
|---|---|---|
| `topology.py` | pairs, mirrors, cascodes, net roles | `I` lines (see the reader below) |
| `review.py` | ranked design-review findings | a `Circuit` |
| `opcheck.py` | regions, gm/ID against plan, H4 rules | `OP` lines per device |
| `sizing.py` | proposals, sweep plans, Pareto | a `Circuit`, findings |
| `options.py` | ranked topology options | a spec |
| `testbench.py` | bench plans: roles, values, tiers | pin names |
| `corners.py` | worst corner, Monte Carlo yield bound | a `SimTable` |
| `tiers.py` | the verification ledger, system model | journal entries |
| `psf.py` (`check_spec`, `compare_runs`, `measure_ac`) | spec checks, AC metrics | a `PsfData` |
| `audit.py`, `journal.py`, `verify.parse_si` | the record | nothing transport-specific |

## What stays behind

`vnc.py`, `colorchan.py`, `pixel.py`, `terminal.py`, `keymap.py`, `ciw.py`,
`shell.py`, `remote.py`, `skillcheck.py`, `skill/agent.il`, and the SKILL
half of `transaction.py` and `session.py`. They are the keyhole.

## The new pieces

### 1. Netlist reader (`spice/netlist.py`)

Read a SPICE netlist (written by hand, or by Xschem with `xschem -n -s -q`)
into the same `Circuit` the Virtuoso reader builds, by emitting the `I` line
format `topology.py` already parses:

```
XM1 outn inp tail VSS sky130_fd_pr__nfet_01v8 L=0.15 W=4 nf=2 m=1
  ->  I XM1 sky130_fd_pr__nfet_01v8 w=4u l=0.15u nf=2 m=1 | D=outn G=inp S=tail B=VSS
```

- Terminal order comes from the PDK profile (SKY130 fets: d g s b).
- Join `+` continuation lines; flatten one level of `.subckt` for the cell
  under review; keep `.param` values and evaluate plain `{expr}` with numbers,
  reporting anything it cannot evaluate rather than guessing.
- **Units.** SKY130's models set `.option scale=1.0u`, so `W=4` means 4 um.
  The profile carries the scale and the reader applies it. Getting this wrong
  makes every gm/ID and min-length check off by a factor of a million.
- `CELL_PATTERNS` already matches `nfet`/`pfet`, so the device kinds work.

### 2. Operating point (`spice/oppoint.py`)

Run `.op` and write the same table `oppoint.ocn` writes
(`OP XM1 region=2 id=... gm=... gds=... vgs=... vds=... vth=... vdsat=...`),
so `opcheck.py` reads it unchanged.

- SKY130 fets are BSIM4 instances inside subcircuits; the values are vectors
  such as `@m.xm1.msky130_fd_pr__nfet_01v8[gm]`. Save them explicitly
  (`.save`), and check the names on the installed ngspice with `show` before
  relying on them.
- BSIM4 in ngspice reports no region. Compute it in Python, with the numbering
  `opcheck.REGIONS` uses: subthreshold if vgs < vth, triode if vds < vdsat,
  else saturation (signs flipped for pfets).

### 3. Testbench writer (`spice/bench.py`)

Turn a `testbench.Bench` (the plan is unchanged: every pin one role, every
value from the spec, supplies as design variables) into SPICE instead of a
schematic: `V`/`I` sources, `C`/`R` loads, the DUT as an `X` instance,
`.param v_VDD=0.9`. The real tier instantiates the chip's real subcircuits.
Verification is exact and cheap: parse the written netlist back with the
reader above and compare every connection with the plan, as `verify()` does.

### 4. Runs, measured in Python (`spice/runner.py`)

The OCEAN back end measures inside the simulator because only a few hundred
bytes can come back through the pixels. Here there is no keyhole, so
**simulate in ngspice, measure in Python**:

- ngspice in batch mode (`ngspice -b`) writes a raw file per run
  (`set filetype=ascii` while developing, binary once a reader is tested).
- A raw-file reader returns a `PsfData`, so `psf.measure_ac` (gain, UGBW,
  phase and gain margin, -3 dB) works unchanged; transient settled reads use
  `simcheck.settled`.
- Each run becomes a `SimRow`, and a sweep a `SimTable`, the same structure
  `parse_table` returns, so `read_sim_table`, `corners.py` and `tiers.py` need
  no change. Writing the same `AGRES`/`ROW`/`AGEND` text as a record is cheap
  and keeps the audit trail identical.

### 5. Corners and Monte Carlo

- **PVT.** `ocean.expand_pvt` already produces the run list. One ngspice
  process per run, because switching `.lib` sections inside one session is
  unreliable: `.lib "<sky130.lib.spice>" ss`, `.temp -40`, `.param v_VDD=0.81`.
  Run them in parallel, one per core and pinned (`taskset`): the PUF project
  measured unpinned ngspice at about 3x slower.
- **Monte Carlo.** SKY130 mismatch lives in the `*_mm` sections
  (`.lib ... tt_mm`); each iteration is a process with its own
  `.option seed=N`, so a run is reproducible and a failed iteration is just a
  missing row. `corners.summarise_monte_carlo` and the Clopper-Pearson bound
  are unchanged.

### 6. Run health (`simcheck.py` additions)

Add ngspice's own phrases to `TROUBLE` and `DONE_MARKERS`: "Timestep too
small", "singular matrix", "gmin stepping failed", "source stepping failed",
"no convergence", "Could not find include file", and the batch run's exit
status. A run whose exit code is non-zero is `status=error` whatever the log
says.

### 7. Edits

`sizing.py` proposals are (instance, parameter, value) triples. Apply them to
the netlist (or the Xschem `.sch` property) as a text edit, keep the
before/after pair, re-read and compare: the same transaction contract as
`transaction.py`, with a file instead of `dbSave`. Writes go to a working copy,
never to the source the designer is editing.

### 8. The server

Keep one tool vocabulary. A second entry point, `spice-design-mcp`, that
registers the transport-independent tools with path-based arguments
(`review_netlist(path)`, `check_operating_point(path)`, `plan_testbench(...)`,
`pvt_run(...)`, `summarise_corners`, `verification_status`, `audit_report`)
and none of the VNC ones. The plugin's skills stay as they are, with a short
section per back end.

## Order of work, each finished and tested before the next

| Phase | Done when |
|---|---|
| 1. Netlist reader, `review` on a SKY130 5T OTA | the review finds the pair, the mirror and a planted mismatch, same as the Virtuoso path on the same topology |
| 2. Operating point | regions and gm/ID for the OTA match a hand calculation |
| 3. Bench writer, runner, raw reader, AC metrics | gain, UGBW and phase margin match ngspice's own `meas` within 0.1 dB / 1 % / 0.5 deg |
| 4. PVT and Monte Carlo | a 5-corner x 3-temperature x 3-supply grid and 200 mismatch runs inside the PUF project's 20-minute two-core budget |
| 5. Sizing loop and ledger | a proposal applied, re-run, compared and recorded, tier by tier |
| 6. Later: Xschem schematics, Magic/KLayout DRC, netgen LVS, extraction | the PUF project's flow already runs these; wire them in as tiers |

## Risks worth knowing first

- **SKY130 scale.** `W=4` is 4 um only because of `.option scale=1.0u`.
- **Model-load time.** The full SKY130 `.lib` takes seconds to parse per
  process; the PUF project's "slim" mode includes only the fet files it needs.
  Multiplied by a PVT grid, this decides the run time.
- **ngspice versions differ** in raw-file details and device parameter names.
  Pin one version, as the PUF project does.
- **Mismatch is only in the `_mm` sections**, and a Monte Carlo run on plain
  `tt` silently has none. The runner should refuse that combination.
- **Open-PDK numbers are not commercial-PDK numbers.** Say so wherever a
  result could be read as one.
