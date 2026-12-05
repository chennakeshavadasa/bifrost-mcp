---
description: Plan, build and run a testbench for a block - ideal sources first, then the chip's real loads
argument-hint: <library> <cell> [ideal|real]
---

Build a bench for `$ARGUMENTS`.

Ideal tier first, always: analogLib sources and loads, so that a failure is the
block's own rather than something the surrounding cells did. Only once the
block is verified against the ideal bench is the real tier worth building.

## 1. Plan, and show it

`plan_testbench` writes nothing. Every pin on the symbol needs exactly one
role, and **every value comes from the designer's spec** — supply, bias
current, input level, clock period. A role with a missing number is refused,
which is correct: ask for it rather than inventing one.

Show the plan before building, and read out anything under `defaulted`.

## 2. Build, and check the build

```
build_testbench("<bench cell>", confirm=true)
```

Built by SKILL in the scratch library and then read back, with every
connection compared against the plan. **If `verified` is false, stop and show
the designer the problems** — do not simulate a bench that did not build as
planned. An existing bench is never overwritten; a rebuild needs a new name.

Then ask them to open it and look at it. A bench nobody reviewed is a result
nobody should trust.

## 3. Run it, and read it after settling

```
testbench_script(...)   →   run_ocean(..., confirm=true)
check_sim_log("~/.bifrost/ocean.log")     # before reading any number
read_sim_table(..., spec={...})
```

`check_sim_log` first, every time. A number from a run that did not converge
is worse than no number: it is plausible, and it will be defended in a review.

A transient read that is still moving is withheld rather than quoted — extend
the transient instead of reporting it. THD is refused unless the window holds
a whole number of periods.

## For the real tier

Pass `tier="real"` with the chip's own cells and how each connects. Read
`still_ideal` back to the designer: it says what has not been replaced yet, and
that is exactly the part the result does not yet cover.
