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

## What to report

**An estimate, not a bound.** Give the failure rate with its 95 % interval,
the sigma equivalent, the number of simulations, and the regions it sampled
(where in the variation space the block fails). Then the assumptions the
result lists, above all that a failure region the search did not find is not
in the estimate. If the verdict says "rough" or that the model is wrong about
where the failures are, report that and not the number. A run that did not
finish counted as a failure; say how many there were.
