# Design down, verify up

![the flow](design-flow.png)

*The designer's own methodology slide. This project implements the blue and
green boxes; the orange ones stay with the designer.*

The methodology this project implements. Design proceeds downward from a spec;
verification proceeds upward from the devices; and a debug step runs **after
every check, not only at the end**, fixing at the lowest level that is wrong
and resuming from there.

What follows is the flow with the tool that implements each step, and an honest
note where nothing does yet.

## Why verify upward

Because a failure at the top is almost never caused at the top. If the
integration result is wrong and you start debugging there, you are debugging a
system whose blocks were never individually confirmed. Verifying upward means
each tier stands on one that has already been checked, so when something fails
the search space is one tier, not the whole design.

The cheapest tier is first on purpose:

| Tier | Costs | Catches |
|---|---|---|
| Checks | one read, no simulation | wiring, matching, ratios, min-L |
| Operating point | one DC analysis | devices in triode, gm/ID off plan |
| Block alone | one AC run | gain, bandwidth, margins |
| Block in context | PVT, Monte Carlo | the corners |
| Integration | full run | interface and loading mistakes |

Running `review_schematic` before a simulation costs a second and routinely
removes the reason the simulation would have been confusing.

## The design side

**System spec** and **block specs.** Yours. A spec here is a dict —
`{"dc_gain_db": {"min": 60}, "phase_margin_deg": {"min": 60}}` — which
`check_spec` and `measure_ac` both take.

**Topology options (H3).** `topology_options(spec, vdd)` returns two or three
ranked candidates, each with why it fits, what it costs, its risks and what to
verify first, and lists every structure that cannot meet a hard limit with the
number that rules it out: swing lost to stacked overdrives, an input range that
misses the required common mode, a supply too low to bias the stack, or a gain
shortfall with the gm/gds per device it would take. The library is the slide's:
inverter-based for low noise, cascode and two-stage for gain, folded cascode
for a wide input range, and auto-zero (clocked) or chopping (continuous time)
added when the offset spec is tighter than sizing gives cheaply. The estimates
are first order from generic assumptions (intrinsic gain, overdrive,
threshold), not process data; pass the designer's own. The designer picks or
adds one, and `choose_topology` records the pick with its reason so the audit
carries it.

**Sizing by method (H4).** `propose_sizing(goal=...)` where the goal is gain,
bandwidth, noise, matching, headroom, power, or `fix`. Every proposal is a list
of `(instance, parameter, value)` that goes straight into a transaction, and
every one names what gets worse. `plan_sweep` builds candidates and
`pareto_rank` keeps the ones that are real choices. To size from the process
rather than from textbook scalings, `gmid_characterise` sweeps one device on
the designer's own models; `gmid_explore` shows the trade-off per length and
gm/ID, and `gmid_size` turns the designer's choice into W and an operating
point, with the plan entry that `check_operating_point` later checks.

The H4 rules are checked rather than remembered:

- *gm/ID from noise, BW, swing* — `check_operating_point` compares each
  device's gm/ID against the role it plays, or against an explicit plan.
- *load gm 2–3x below input gm* — checked, needs an operating point.
- *long L in current mirrors* — checked from the netlist alone.

**Drawing (H5).** Not enforced, and worth saying why: signal left to right and
notes on every sheet are conventions for a human reader of the sheet, and this
tool never draws. It edits parameters on devices that already exist and reads
the netlist. Placement and annotation stay with the designer.

**Schematic.** Edited as a transaction: `tx_begin` snapshots, `tx_stage`
queues, `tx_diff` is what you show the designer, `tx_commit` applies every
change with a verified readback and rolls the whole set back if any one fails,
in one call where agent.il has `ag_txCommit` (1.5.0;
[transactions.md](transactions.md)).

## The verification side

**Checks (nets, sizes, rules).** `review_schematic`. Ranked findings, each with
why it matters. No simulation, no round trips — it runs on a netlist that was
already read.

**Operating point (regions, gm/ID as planned).** `check_operating_point`, fed
by `examples/ocean/oppoint.ocn`, which writes a plain table rather than PSF
structs that vary by version. This is the tier most often skipped and the one
that most often explains everything above it: a pair in triode makes every
later number fiction.

**Block alone.** An AI testbench with ideal sources (H2): `plan_testbench`
maps every pin on the block's symbol to a role whose values come from the spec
(supply, bias, input level, clock) and refuses to invent any; `build_testbench`
builds it in the scratch library by SKILL from a data file (wire stubs and net
labels, nothing clicked, never overwriting) and reads it back to verify every
connection. `testbench_script` writes OCEAN that measures inside the simulator
and writes a small results table; `read_sim_table` reads it exactly, never
counts a failed run as passing, and withholds a transient value still moving at
the end of the run. Slew, settling, overshoot, THD and noise are measures over
a window or band the spec gives; `rejection_script` drives the same bench
differentially, in common mode and from each supply, and `summarise_rejection`
gives CMRR and PSRR. A hand-written OCEAN script works too: `run_ocean`, then
`measure_ac`, then `compare_measurements`. Always `check_sim_log` first. After
a sizing is chosen, one confirming run (`label="confirm"`) is compared with
what the sweep predicted.

A bench the designer already has in Maestro is read with `maestro_read`, run
as a batch Virtuoso with `maestro_run` (scratch library only: a run saves a
history into the view) and read back per output and corner with
`maestro_results`.

**Block in context.** The real tier of the bench (`plan_testbench(...,
tier="real")`) puts the chip's own load, bias and clock cells in place of the
ideal sources. `pvt_script` runs it at every combination of process corner,
temperature and supply (each supply is a design variable of the bench), as one
OCEAN script writing one row per corner; `summarise_corners` names the worst
value of each spec metric, its corner and its margin, and never counts a corner
that did not complete as passing. `monte_carlo_script` runs the statistical
models; `summarise_monte_carlo` gives the distribution, the sigmas to each
limit, and the yield with a one-sided Clopper-Pearson lower bound, because a
yield measured on 200 samples is a bound, not a fact. Model files are the
designer's, given at run time, and never stored here.

**Layout (DRC and LVS).** `drc_run` and `lvs_run` run the site's own Calibre
with the designer's deck, through the remote shell: one generated script
streams the layout out with `strmout`, netlists the schematic with `si` (LVS),
writes the control file and runs Calibre, in a directory of its own, reading
the library and writing nothing in it. `read_drc` lists every rule with
violations and the total; `read_lvs` gives CORRECT or INCORRECT, the object
counts and the discrepancies, and the extraction report's errors. Reports are
cut down on the EDA machine first, so only that crosses the pixels. A deck
that did not compile is never a clean layout.

**Integration.** `compare_to_model` compares the assembled system's numbers
with the designer's system model (their behavioural model or budget), each
within the tolerance they give; none is assumed. A difference is located from
the ledger below: blocks not yet verified in context are the first suspects,
and if every block is, the interfaces (loads, supplies and references the
real-tier benches did not include) and the model itself are.

**The ledger.** Name the block (`block=`) when calling `review_schematic`,
`check_operating_point`, `read_sim_table`, `summarise_corners`,
`summarise_monte_carlo`, `read_drc` or `read_lvs`, and the result is recorded
against its tier.
`verification_status` says how far each block is verified (every tier below
cleared), what to run next, and flags any result that stands on a tier not yet
cleared. Findings stay open until fixed or accepted by the designer with
`record_tier`, which marks the entry as theirs. The record is the session
journal, so it survives a restart and appears in the audit report.

**Sign-off.** `check_spec` against the system-level numbers, the ledger, plus
`audit_export` for the record.

## The debug step

Not a phase at the end; a loop that runs after every check.

1. **detect** — a check failed, and which one
2. **locate** — which block, which node
3. **cause** — the model, or the operating point
4. **report to the designer** — before fixing anything that is a judgement call
5. **fix at the lowest level that is wrong** — not at the level that complained
6. **resume from there** — not from the top

Step 5 is the one agents get wrong. A failing AC result whose cause is a
transistor in triode is fixed at the device, and verification resumes at the
operating point tier — not by adjusting the thing that reported the failure.

## Support

**Monitor** — `check_sim_log`, and `settled()` for transients. Alive,
converged, settled? Asked of every run before any number is read, because a
result from a run that did not converge is worse than no result: it is
plausible, and it will be defended in a review.

**Recorder (H1)** — `audit_report` and `audit_export`. Each decision with its
reason, numbers attributed to the file they came from, one rule per finding,
and status from evidence. `audit_export` also writes a replay script: the same
changes as plain SKILL, one call per line, each with its previous value in a
comment, so the work can be reviewed, reproduced or undone by someone without
this tool.

**Optimiser** — optional, and for final fine-tuning only, because an
optimiser pointed at an unverified circuit will happily find a sizing that
exploits a modelling artefact. `optimise_start` therefore refuses a block the
ledger has not cleared through block alone. It moves only design variables
the designer has put on the DUT (`w=w_in`), within the designer's bounds,
with a deterministic pattern search: each round is one OCEAN script of the
best point's neighbours and the last good move repeated. Less spec violation
wins first, then the designer's objective (or, with none, the largest
smallest margin), then margin. It ends in a proposal, never a write, and
flags a result that sits on a bound; the confirming run, operating point and
corners follow as for any other change.

## Where the designer stays in charge

The diamonds on the flow above are designer reviews, and they are real:

- the **spec** is yours
- the **topology** is yours
- whether a finding is a real problem is yours — a deliberate asymmetry is a
  normal thing to find in a working circuit, which is why every finding is
  phrased as a question
- **sign-off** is yours

Everything here produces evidence, not verdicts.
