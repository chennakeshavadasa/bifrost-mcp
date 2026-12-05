---
description: Run a verified block across PVT corners and Monte Carlo, and report worst case and yield
argument-hint: <bench cell> [pvt|mc|both]
---

Run `$ARGUMENTS` everywhere the chip will put it.

Do this **after** the block meets its spec at the typical corner, not before.
Corners on a block that does not yet work is 27 runs to learn something one run
already said.

The model files, sections and the Monte Carlo section are the **designer's, from
their PDK**. Ask for them. Never guess a path, and never write one into the
repository.

## PVT

```
pvt_script(<bench>, analyses, measures,
           processes={...}, temps=[...], supply_tolerance=...)
run_ocean(..., confirm=true)
check_sim_log("~/.bifrost/ocean.log")
summarise_corners(..., spec={...}, block="<lib>/<cell>")
```

Every combination is one run, so three processes x three temperatures x three
supplies is 27. Say the number before starting it. The extremes usually
suffice if that is too many.

Report per metric: the worst value, **which corner it happened at**, its
margin, and every failing corner. The corner matters as much as the number —
it is what tells the designer where the circuit is weak.

**A corner that did not complete is never a pass.** Name it and say why rather
than quoting the ones that finished.

## Across several machines

Where the designer has more than one machine (`farm_hosts` lists them), the
same grid can run in parallel instead of one corner after another:

```
farm_hosts(probe=true)
farm_plan(<bench>, analyses, measures, processes={...}, temps=[...],
          supply_tolerance=..., licence_feature="<feature from license_status>")
farm_run(<plan>, confirm=true)
farm_status(<plan>)
farm_collect(<plan>, spec={...}, block="<lib>/<cell>")
```

**The licences decide how wide, not the machines.** Twenty-seven corners on
four machines are still twenty-seven simulator tokens, only all at once.
`farm_plan` reads what is free now and keeps `farm.leave_free` for the team;
with nothing to spare it plans nothing, and `farm_run` holds back shards that
would take tokens others need. Say the plan (shards, hosts, how many at once
and which limit decided it) before `farm_run`. Never pass `free_licences`
unless the designer gave you the number.

A machine is only used if it runs a command, finds the simulator, and shares
the simulation directory both ways; `farm_hosts` says which failed and why.
Adding a machine (`farm_add_host`, `confirm=true`) is the designer's call;
`farm_remove_host` only narrows. When quoting the worst corner, name the host
it ran on: `farm_collect` puts it in every row.

One Monte Carlo run splits the same way, by iteration block:

```
farm_monte_carlo(<bench>, analyses, measures, iterations=..., variation="mismatch",
                 model_files=[[...]], licence_feature="<feature>")
farm_run(<plan>, confirm=true)
farm_collect(<plan>, spec={...}, min_yield=..., block="<lib>/<cell>")
```

Each shard runs its own contiguous block of one sampling sequence, so the
blocks together are one run, never several that may repeat each other. If
`farm_collect` reports duplicated samples, this release did not honour the
split: say so, quote no yield, and run it on one machine.

## Monte Carlo

```
monte_carlo_script(<bench>, analyses, measures, iterations=..., variation="mismatch",
                   model_files=[[...]])
summarise_monte_carlo(..., spec={...}, min_yield=..., block=...)
```

Measures must be scalars here; a settled transient read is refused.

**Quote the yield with its lower bound, not the raw fraction.** 200 of 200
passing supports about 98.5 % at 95 % confidence — not 100 %. Reporting 100 %
from 200 samples is the kind of number that gets repeated in a review and is
not true.

Give mean, sigma, mean +/- 3 sigma and the sigmas to each limit. Failed
iterations are excluded and called out: find out why before quoting anything.

OCEAN's Monte Carlo commands differ between releases. Read the first log
rather than assuming the run did what was asked.
