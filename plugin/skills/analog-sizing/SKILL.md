---
name: analog-sizing
description: Decide what to build and what to change in an analog circuit, and apply it safely - ranked topology options for a block spec (H3), gm/ID lookup tables characterised on the designer's own device models and sizing from them, gm/ID-driven sizing proposals for gain, bandwidth, noise, matching, headroom or power, parameter sweeps ranked by Pareto dominance, and all-or-nothing transactional edits that roll back if any write fails, a fenced optimiser for final fine-tuning of design variables, Bayesian sizing for when simulations are expensive, and a surrogate model of every run so far. Use when asked which topology or architecture to use for a block, or to size, resize, tune, improve, optimise or fix an analog circuit, or to change a device parameter in Virtuoso.
---

# Changing an analog circuit

## Before sizing: topology options (H3)

When the block has a spec but no topology yet, ask for ranked options rather
than reaching for a favourite:

```
topology_options({"dc_gain_db": {"min": 50}, "output_swing_v": {"min": 0.5},
                  "input_cm_v": {"min": 0.0, "max": 0.4}}, vdd=1.8)
choose_topology("lna_ota", "folded_cascode", "<the designer's reason>",
                alternatives=["two_stage"])
```

It returns two or three candidates, each with why it fits, what it costs, its
risks and what to verify first, plus every structure that **cannot** meet a
hard limit and the number that rules it out (swing lost to stacked overdrives,
an input range that misses the required common mode, a supply too low to bias).
A tight offset spec adds auto-zero (clocked blocks) or chopping (continuous
time).

The estimates are first order and use generic assumptions, not process data.
Pass the designer's own `assumptions` (intrinsic gain, overdrive, threshold)
when they have them. **The topology is the designer's call**: show the
candidates, let them pick or add their own, and record that choice with its
reason through `choose_topology` so the audit carries it.

## Size from the process: gm/ID tables

Textbook scalings are not a deep-submicron process. Characterise each device
type once, on the designer's own models, and size from that table:

```
gmid_characterise("<their nmos model>", "n", lengths=[1.5e-7, 3e-7, 6e-7, 1.2e-6],
                  vdd=0.9, model_files=[["<their models.scs>", "tt"]])
run_ocean("~/.bifrost/gmid/<model>_n.ocn", confirm=true)
check_sim_log("~/.bifrost/ocean.log")
load_gmid_table("~/.bifrost/gmid/<model>_n.txt")
gmid_explore("<model>")                          # the trade-off, per L
gmid_size("<model>", l=1.2e-7, gm_id=15, gm=1.2e-3, instance="M1")
```

The model name, the model file and the section are the designer's: ask, and
never write them into the repository. For a subcircuit model, `op_path` names
the device inside it (often `M0.main`; ask). The table stays on the EDA
machine and in the session; never save or paste it elsewhere.

`gmid_explore` shows current density, gm/gds, fT and VDSAT per length and
gm/ID. **Choosing gm/ID and L is the designer's**: high gm/ID for noise and
efficiency, low for speed and for mirrors that must match, long L for gain.
`gmid_size` gives W, ID, gds, Cgg, VGS and VDSAT from that choice. Lengths are
never interpolated and a gm/ID the device cannot reach is refused. Its `plan`
goes to `check_operating_point` once built, so the circuit is checked against
the choice. A W far from the characterised width is flagged: use fingers.

## Ask for proposals rather than improvising

```
propose_sizing("agent_scratch", "ota_5t", "gain")
propose_sizing("agent_scratch", "ota_5t", "fix")    # from the review's findings
```

Goals: `gain`, `bandwidth`, `noise`, `matching`, `headroom`, `power`, `fix`.

Each proposal is a list of `(instance, parameter, value)` that goes straight
into a transaction, a rationale, first-order effect estimates, and — the part
that matters — **what gets worse**. Say that part out loud. In analog design
nothing improves alone, and a proposal presented without its cost is advice a
designer cannot use.

These are textbook scalings. In a deep-submicron node they are sublinear and
short-channel effects matter. Simulate before reporting anything as an
improvement.

## When it is a trade rather than a fix, explore it

```
plan_sweep("agent_scratch", "ota_5t", ["M1","M2"], "l", [1,2,4,8])
# apply each in its own transaction, simulate, measure
pareto_rank(candidates, {"dc_gain_db":"max","ugbw_hz":"max","area_um2":"min"})
```

The Pareto front is the set where no choice is free. **Show it to the designer;
do not pick from it.** Changing one thing, simulating, and changing it again is
a slow bisection done by hand, and it hides the shape of the trade.

## Apply changes as a transaction, never one at a time

```
tx_begin("size", "agent_scratch", "ota_5t")   # snapshots every device
tx_stage("size", "M1", "l", "120n")
tx_stage("size", "M2", "l", "120n")
tx_diff("size")                               # SHOW THIS to the designer
tx_commit("size", confirm=true)
```

Every write is verified against a readback. If any one fails, the changes
already applied are put back before the call returns. Half a differential pair
resized is worse than none of it — and individual `set_param` calls can leave
exactly that if the link drops between them.

**If a commit returns `clean: false`, stop.** The cell is in a mixed state and
needs a person. Say so plainly and do not keep working on it.

`tx_revert("size", confirm=true)` undoes a committed set.

## Writes are verified, and sometimes they do not take

`set_param` and every transactional write re-read the value from the database
and compare. Read the `verification` block:

| status | meaning |
|---|---|
| `verified` / `normalised` | the database holds what you asked for (`2.4u` and `2.4e-06` are the same answer) |
| `MISMATCH` | it does not. A CDF callback clamped or overrode it. **Do not report the change as made.** |
| `unverified` | the two could not be compared — often a bare `M`, which means milli to Spectre and mega to some CDF forms. Go and look. |

## Fine-tuning a block that works: the optimiser

Only after the block passes alone (the ledger enforces it), and only over
design variables the designer has put on the DUT (`w=w_in` on the devices of
the scratch copy), within their bounds:

```
optimise_start("ota_power", "ota_tb_ideal", analyses, measures,
    variables={"w_in": {"min": 1e-6, "max": 8e-6, "start": 2e-6}},
    spec={"dc_gain_db": {"min": 50}}, objective={"metric": "power_w", "goal": "min"},
    block="agent_scratch/ota")
run_ocean(<script>, confirm=true)    # then, each round:
optimise_step("ota_power")           # reads the round, writes the next
```

Each round is one script; it stops when the step is below 1/64 of the range
or the rounds run out. **The result is a proposal**: show the start and the
best point side by side, say which variables sit on a bound (the bound, or
the model, is limiting), and let the designer decide. Then the confirming
run, `check_operating_point` and the corners, as for any change.

### When simulations are expensive: Bayesian sizing

`bo_start` takes the same arguments, fences and spec as `optimise_start`,
plus a budget of simulations (40 by default) and the runs per script (4). It
fits a model to every run so far and spends each simulation where that model
expects the most: first where the spec is likely met, then where the
objective is likely to improve. Loop `run_ocean` and `bo_step` until it
stops; `bo_status` says why each round chose what it did. On analytic circuit models it reached the same optimum in about a
third of the pattern search's simulations (`benchmark/results/optimisers.json`);
that is a measurement on formulas, not on a simulator. Its proposal is a point
that was simulated, never a prediction; report it exactly as above.
Or hand the loop over: `mission_start` takes the same plus a budget and corners,
runs every round on the server and stops at checkpoints to ask; follow it with
`mission_status(name, wait_s=600)`, then `mission_continue` or `mission_stop`.

## What sets the gain and the poles: the formulas

Before changing a device, know which symbol it is in.
`small_signal(lib, cell, ["inp", "inn"], "out", op_table=path, load_cap="2p")`
solves the schematic's small-signal model for Vout/Vin and returns the DC gain
and every pole and zero, each with the shortest formula within 10 % of the
exact value (`gm_M1/(gds_M1 + gds_M3)`; matched devices share a symbol). Use
it to say why a change will help ("the first pole is (gds1+gds3)(gds6+gds7)/
(Cc*gm6), so raising gm6 moves it down"), and check its phase margin against
the simulated AC response, which stays the evidence.

## What the runs so far already say: the surrogate

Every runs table read (`read_sim_table`, `summarise_corners`, `optimise_step`,
`bo_step`, `farm_collect`) is kept as training data for its bench.
`surrogate_fit("ota_tb_ideal")` fits a model per metric and grades it on runs
it was not shown; `surrogate_predict(bench, points)` gives a mean and a 95 %
band at untried points, flagged where it is extrapolating. Use it to choose
what to simulate, never as a result: **a prediction is not a measurement**.
If the verdict says the model does not predict held-out points, say so and do
not use it. `surrogate_learn(path)` adds a table that was not read here.

## A new cell from a manifest

`build_schematic(manifest, confirm=true)` creates a schematic, and with
`"symbol": true` its symbol, in the scratch library: instances, parameters,
`nets` as `{"net": ["M1.D", ...]}`, and pins. Show the designer the manifest
before building. Connectivity is by net name, so placement is optional;
coordinates given are used exactly. It is read back and checked terminal by
terminal: if `verified` is false, stop and show the problems. To start from an
existing cell, `manifest_from_schematic(lib, cell, new_cell=...)`, change it,
then build it under the new name. Nothing existing is ever overwritten.

## Work on a copy

```
copy_cell("demo_lib", "ota_2stage", "agent_scratch", confirm=true)
```

Writes are refused outside the scratch allowlist. Bring the cell in, work
there, and hand the result back for the designer to merge.
