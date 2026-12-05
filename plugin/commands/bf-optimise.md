---
description: Fine-tune design variables on a block that already works, ending in a proposal
argument-hint: "<run name> <bench cell> <objective: metric to min or max>"
---

Fine-tune `$ARGUMENTS`.

This is the last step, not a way to reach a working design. It moves design
variables within bounds the designer set; it cannot change a topology, and it
will happily find a sizing that exploits a modelling artefact if pointed at a
circuit nobody verified. The ledger enforces that the block passes alone
before this will start, and that fence is doing real work — do not look for a
way around it.

Requires: design variables already on the DUT devices in the scratch copy
(`w=w_in` and so on), and **the designer's bounds** for each.

```
optimise_start("<run>", "<bench>", analyses, measures,
               variables={"w_in": {"min": ..., "max": ..., "start": ...}},
               spec={...}, objective={"metric": "...", "goal": "min"|"max"},
               block="<lib>/<cell>")
run_ocean(<script>, confirm=true)
optimise_step("<run>")        # reads the round, writes the next
```

Then loop: `run_ocean`, `optimise_step`, until it stops. It stops on its own
when the step falls below 1/64 of the range or the rounds run out.
`optimise_status` says where a run has got to.

Tell the designer up front roughly how many simulations this is.

## What to report

**The result is a proposal, never a write.**

Show the start point and the best point side by side, with the objective and
every spec metric at both. Then say which variables **sit on a bound** — that
is the important part. A variable resting on its limit means the bound is
what is binding, or the model is, and the real answer is outside the box they
drew. It is not an optimum.

Then it is a change like any other: the designer decides, it goes in as a
transaction, and it gets a confirming run, `check_operating_point` and the
corners before anyone calls it done.
