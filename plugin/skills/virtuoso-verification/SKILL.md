---
name: virtuoso-verification
description: Verify an analog circuit in tiers, cheapest first - structural checks, DC operating point and gm/ID against plan, simulation run health, then AC measurements against a spec and a before/after comparison, then DRC and LVS with the designer's Calibre deck. Keeps a per-block ledger of which tiers have passed, and compares the integrated system with its system model. Use when asked whether a circuit works, to simulate or measure it, to check gain, bandwidth or phase margin, to read a simulation log or PSF result, to confirm a change actually helped, to run DRC or LVS, how far a block is verified, whether the system matches its model, or to estimate a rare (high-sigma) failure rate.
---

# Verifying, cheapest tier first

Verification runs upward from the devices. Each tier stands on one already
checked, so when something fails the search space is one tier rather than the
whole design. The debug step runs **after every check, not only at the end**.

| # | Tier | Tool | Catches |
|---|---|---|---|
| 1 | Checks | `check_schematic` + `review_schematic` | unconnected nets, then matching, mirror ratios, min-L |
| 2 | Operating point | `check_operating_point` | devices in triode, gm/ID off plan |
| 3 | Run health | `check_sim_log` | did it converge? did it settle? |
| 4 | Block alone | `measure_ac` | gain, bandwidth, stability margins |
| 5 | Did it help? | `compare_measurements` | regressions you would otherwise miss |

Tier 1 costs a second and no simulation. Run it first, always.

The benches for the tiers above (a generated bench with ideal and then real
sources, PVT corners and Monte Carlo) are in the virtuoso-testbenches skill;
the ledger and integration against the system model are below.

It is two checks and they find different things. `check_schematic` runs
Virtuoso's own `schCheck` and reports what the tool itself knows: unconnected
nets, floating pins, overlapping instances, shorts, solder-dot errors. It does
not save, so it is safe on a cell you have not copied yet. `review_schematic`
then reports what `schCheck` has no opinion about, because none of it is an
error in CAD terms: a differential pair whose halves differ, a mirror ratio
built by changing finger width, a minimum-length device in a current source.

A schematic that passes `schCheck` cleanly can still be a bad analog circuit.
That is the whole reason the second check exists.

## Tier 2: the one most often skipped

```
check_operating_point("~/.bifrost/oppoint.txt", "agent_scratch", "ota_5t",
                      plan={"M1": {"gm_id": 16}})
```

Every device's region, its gm/ID against the role the topology says it plays or
against your explicit plan, and whether it has headroom left for the slow
corner. It also checks two sizing rules: the load's gm two to three times below
the input pair's, and long channels in current mirrors.

**A differential pair sitting in triode makes every AC number above it
fiction — and nothing in the AC result says so.** This is why tier 2 comes
before tier 4.

`examples/ocean/oppoint.ocn` writes the table this reads. It is a plain format
on purpose: PSF op-point structs vary by version and simulator.

## Tier 3: before you read any number

```
check_sim_log("~/.bifrost/ocean.log")
```

Alive, converged, settled? A number from a run that did not converge is worse
than no number: it is plausible, and it will be defended in a review. If
`usable` is false, say so and **stop**.

## Tier 4 and 5: measure, and compare

```
psf_summary("~/sim/ac.psf")          # what are the traces actually called?
measure_ac("~/sim/ac.psf", "out", label="before")
run_ocean("~/sweep.ocn", confirm=true)
measure_ac("~/sim/ac2.psf", "out", label="after",
           spec={"dc_gain_db": {"min": 60}, "phase_margin_deg": {"min": 60}})
compare_measurements("before", "after")
```

Metrics: `dc_gain_db`, `ugbw_hz`, `phase_margin_deg`, `gain_margin_db`,
`bandwidth_3db_hz`. If a measurement comes back noting the response never
crosses unity, believe it — a phase margin quoted from the wrong crossing is
worse than no number.

`run_ocean` detaches, because a simulation inside the CIW blocks the only input
channel for as long as it takes, and a blocked CIW is indistinguishable from a
crashed one over VNC. Poll the log with `cat_file` or `shell_run`.

## When a check fails

1. **locate** — which block, which node
2. **cause** — the model, or the operating point
3. **report to the designer** before fixing anything that is a judgement call
4. **fix at the lowest level that is wrong**, not the level that complained
5. **resume from that tier**, not from the top

A failing AC result whose cause is a device in triode is fixed at the device,
and verification resumes at tier 2. `propose_sizing(goal="fix")` turns the
findings into concrete changes.

## Keep the ledger

Name the block (its lib/cell) and each check records its result:
`review_schematic(..., block=...)`, `check_operating_point(..., block=...)`,
`read_sim_table(..., spec, block=...)`, `summarise_corners(..., block=...)`,
`summarise_monte_carlo(..., min_yield=0.99, block=...)`, and for the layout
tier `read_drc(..., block=...)` and `read_lvs(..., block=...)`. Then:

```
verification_status("agent_scratch/ota_5t")
```

says how far the block is verified (every tier below cleared), what to run
next, and flags any result standing on a tier not yet cleared. Findings are
`open` until fixed, or until **the designer** accepts one as deliberate:
`record_tier(block, "checks", "review", "accepted", "<their reason>")`. Record
only what they said; a check they ran by hand is recorded the same way, with
its evidence. Both are marked as theirs in the audit report.

## Rare failures: high-sigma yield

Plain Monte Carlo cannot reach a 6-sigma failure rate. When the designer needs
that tail (a comparator offset, a read margin), `/bf-high-sigma` estimates it
by importance sampling (`high_sigma_start`, then `high_sigma_step` each round,
`high_sigma_status` for where it stands): a few thousand runs. Or hand the
rounds over: `high_sigma_mission` takes the same plus a budget and, for the
rate at several corners, `corners` (one estimate per corner, all in the same
rounds), runs every round on the server and stops at checkpoints to ask;
follow it with `mission_status(name, wait_s=600)`. **An estimate, not a
bound**: quote it with its 95 % interval, the regions sampled and the
assumptions it lists. The default yield statement stays
`summarise_monte_carlo`'s bound.

## Layout: DRC and LVS

The deck, its switches, the layer map and the directory with Virtuoso's
`cds.lib` are the designer's; ask, never guess a path, never write them into
the repository.

```
drc_run("agent_scratch", "ota_5t", "<their DRC deck>", confirm=true)
read_drc("~/.bifrost/pv/agent_scratch_ota_5t_drc", block="agent_scratch/ota_5t")
lvs_run("agent_scratch", "ota_5t", "<their LVS deck>", confirm=true)
read_lvs("~/.bifrost/pv/agent_scratch_ota_5t_lvs", block="agent_scratch/ota_5t")
```

Each runs in the background; a read before it finishes says so. A deck that
did not compile, or a stream-out that wrote nothing, is **never** a clean
result: say what the log says. A waiver is the designer's, recorded with
`record_tier(block, "layout", "drc", "accepted", "<their reason>")`.

## Integration: the system against its model, last

When every block is verified in context, compare the assembled system with the
designer's system model. The expected numbers and tolerances are theirs; ask.

```
compare_to_model({"snr_db": {"expected": 70, "tolerance": 1.5},
                  "power_w": {"expected": 1e-3, "tolerance_pct": 10}},
                 path="~/.bifrost/sim/adc_top_tb/nominal.txt",
                 system="agent_scratch/adc_top",
                 blocks=["agent_scratch/ota_5t", "agent_scratch/comp"])
```

A difference is located from the ledger: blocks not verified in context are
the first suspects; if all are, the interfaces and the model itself are.

## Leave a record

```
audit_report()                 # decisions, reasons, evidence
audit_export("~/.bifrost/audit")    # report + data + a replayable SKILL script
```

Show the designer the report, not a transcript. The replay script is the same
changes as plain SKILL, one call per line, each with its previous value in a
comment, so the work can be reviewed, reproduced or undone by someone without
this tool.

**What stays the designer's**: the spec, the topology, whether a finding is a
real problem, and sign-off. You produce evidence, not verdicts.
