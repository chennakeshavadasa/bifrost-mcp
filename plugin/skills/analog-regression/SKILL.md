---
name: analog-regression
description: Catch what a change broke - save a baseline of a verified block's measurements and the design they were measured on, re-run later, and get back what moved, by how much, whether it crossed a spec limit, and which device change caused it. Separates real regressions from simulator noise, from problems that were already failing, and from improvements. Use when asked whether anything broke, to compare against a previous run or last week, to take or list a baseline, or to set up overnight regression checks.
---

# Regression testing for analog

Software teams would not work a day without this. Analog teams find out three
weeks later that the fix which bought 6 dB of gain cost 8 degrees of phase
margin — usually when somebody re-runs a bench for an unrelated reason.

## Take a baseline when a block is good

```
save_baseline("agent_scratch/ota_5t",
              {"dc_gain_db": 56.0, "phase_margin_deg": 68.0, "power_w": 8e-4},
              label="golden",
              spec={"dc_gain_db": {"min": 50}, "phase_margin_deg": {"min": 60}})
```

Take it when the block is **verified** — `verification_status` clear — and the
designer is happy with it. A baseline of an unverified block records a number
nobody trusts and makes every later comparison meaningless.

The **design is recorded with the numbers**: every instance and its
parameters. That is what later lets a comparison say *which device moved*,
not just that something did.

## Check after any change

```
check_regression("agent_scratch/ota_5t",
                 {"dc_gain_db": 62.0, "phase_margin_deg": 52.0, "power_w": 8.1e-4})
```

Read the `verdict` first, then the ranked changes. What it separates:

| | |
|---|---|
| **crossed a spec limit** | `high`. Lead with this. |
| **worse, still inside spec** | `medium`, and usually the most valuable line in the report — margin being spent quietly is exactly what nobody notices until tape-out |
| **outside spec in both runs** | a known problem, not news. Say so rather than reporting it as new. |
| **below the noise floor** | not a change. Default 0.5 %; raise it with `noise_pct` if a bench is genuinely noisy. |
| **measured before, missing now** | treated as a **failure**, never a pass. A measure that errored leaves a run looking clean. |

`regressed` and `failing_spec` answer different questions. A tightened spec
makes a metric fail without anything having regressed; say which it is.

## Report it with the cause

`design_changes` lists what moved since the baseline. Use it:

> Phase margin fell from 68° to 52°, through its 60° limit. One device
> changed since the baseline: M1's length went from 120n to 60n.

"What broke" is half an answer. The half that saves an afternoon is which
change broke it.

## Running it regularly

The point of a baseline is comparing against it without being asked. Offer to
set up a scheduled run: re-simulate the benches for the verified blocks, call
`check_regression` on each, and report only what regressed. Overnight is
usually right — tell the designer how many simulator licences it will take,
and check `license_status` before launching a sweep across several blocks.
