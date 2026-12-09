---
description: Estimate a rare (5 to 7 sigma) failure rate of a verified block by importance sampling, with its interval
argument-hint: "<run name> <bench cell> <spec metric>"
---

Estimate the rare-failure rate for `$ARGUMENTS` with `high_sigma_start`.

This is opt-in and comes after the ordinary checks: the block passes alone
(the ledger enforces it), and its corners and plain Monte Carlo
(`/bf-corners`) are done. Plain Monte Carlo gives an exact bound but cannot
see a failure that happens once in a billion runs; this estimates it from a
few thousand.

Ask the designer for the **variation variables**: design variables the DUT
uses to inject variation (an offset source in series with a gate, a
threshold shift, a current factor), each with its nominal and its sigma from
their mismatch model. Never invent a sigma.

```
high_sigma_start("<run>", "<bench>", analyses, measures,
                 variations={"dvos_m1": {"nominal": 0, "sigma": ...}, ...},
                 spec={...}, block="<lib>/<cell>")
run_ocean(<script>, confirm=true)
high_sigma_step("<run>")      # reads the round, writes the next
```

Loop `run_ocean` and `high_sigma_step` until it stops: at the simulation
budget (3,000 by default) or when the 95 % interval is within the target
(10 % by default) of the estimate. Exploring rounds are small; sampling rounds are 250 runs
each. Say the number of simulations before starting. `high_sigma_status`
says where a run has got to.

Or hand the rounds over with `high_sigma_mission`: the same arguments plus a
budget for the whole job and, when the designer wants the rate at several
corners, `corners` in `mission_start`'s form. Each corner gets its own
estimate, all in the same rounds: one script a round. It runs on the server
and stops at checkpoints to ask (the budget spent before every interval is
within the target; two rounds in a row in which a corner's runs gave no
number; a long licence wait).

```
high_sigma_mission("<run>", "<bench>", analyses, measures,
                   variations={...}, spec={...}, block="<lib>/<cell>",
                   corners={"processes": {"ss": [[<their model file>, "ss"]], ...},
                            "temps": [-40, 125]},
                   budget={"sims": 15000}, confirm=true)
mission_status("<run>", wait_s=600)   # waits for a checkpoint or the end
```

Put each checkpoint's question to the designer, then `mission_continue` (with
more_sims to sample on) or `mission_stop`.

## What to report

**An estimate, not a bound.** Give the failure rate with its 95 % interval,
the sigma equivalent, the number of simulations, and the regions it sampled
(where in the variation space the block fails). Then the assumptions the
result lists, above all that a failure region the search did not find is not
in the estimate. If the verdict says "rough" or that the model is wrong about
where the failures are, report that and not the number. A run that did not
finish counted as a failure; say how many there were. From a mission at
corners, report every corner's estimate, the worst first; a round in which
no run of a corner produced a number was dropped, not counted
(`simulations_dropped`).
