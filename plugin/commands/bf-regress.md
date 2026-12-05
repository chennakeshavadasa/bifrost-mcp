---
description: Compare a block against its baseline and report what moved, and which change moved it
argument-hint: <library> <cell> [baseline label]
---

Check `$ARGUMENTS` for regressions.

1. `list_baselines("<lib>/<cell>")` — if there is none, say so and offer to
   take one. Do not invent a comparison.
2. Re-run the bench and collect the measurements, as in `/bf-bench`.
3. `check_regression("<lib>/<cell>", measurements)`

## Reporting it

Lead with the `verdict`, then the `high` items. For each: what it was, what it
is now, and **whether it crossed a spec limit or merely degraded**. Those are
different and the designer will treat them differently.

Say the cause. `design_changes` lists the devices that moved since the
baseline — a report that says "phase margin fell 16°" is half an answer, and
"and M1's length went from 120n to 60n" is the half that saves an afternoon.

Do not report changes below the noise floor as changes. A report that is
mostly noise stops being read, which costs more than it saves.

**A metric that the baseline measured and this run did not is a failure.**
Not a pass, not an omission. A measure that errored leaves a run looking
clean, and that is the quiet way a regression gets through.

## Taking a baseline

Only when the block is verified — check `verification_status` first — and the
designer says they are happy with it. A baseline of an unverified block
records a number nobody trusts and makes every later comparison meaningless.

```
save_baseline("<lib>/<cell>", measurements, label="golden", spec={...},
              script="<the .ocn testbench_script wrote>",
              table="<the results table it writes>")
```

Give `script` and `table`, so the block can be measured again unattended.

## Afterwards: overnight

The value of a baseline is in comparing against it without being asked.
`run_regressions(confirm=true)` re-runs every baseline that names its script
and table, and reports only what regressed or could not be measured. On the
designer's own machine (the one that reaches the design server), the same runs
from a scheduler and is silent when nothing regressed:

```
bifrost regress          # exit 0, no output: nothing regressed
                         # exit 1: the report; exit 2: could not start
```

for example `30 2 * * 1-5 bifrost regress` in their crontab, whose output
cron mails. Say how many licences the benches take and check
`license_status` first: it starts simulations the team shares.
