---
description: Run the verification tiers in order, cheapest first, and say whether the circuit works
argument-hint: <library> <cell> [sim-log path] [psf path] [trace]
---

Verify `$ARGUMENTS`, working upward from the devices. Do not skip tiers: each
one stands on the one below it, so a failure is localised to a single tier
rather than the whole design.

**Tier 1 — structural.** `check_schematic` then `review_schematic`. Costs a
second, no simulation. The first runs Virtuoso's own `schCheck` (unconnected
nets, floating pins, shorts — it does not save); the second finds what
`schCheck` has no opinion about, because none of it is a CAD error. Report
anything at `high` before going further.

**Tier 2 — operating point.** `check_operating_point` on the op-point table
(`examples/ocean/oppoint.ocn` writes it). Every device's region and gm/ID. A
differential pair in triode makes every AC number above it fiction, and nothing
in the AC result says so. If a device is in triode or cutoff, **stop here** and
report it — there is no point measuring an AC response yet.

**Tier 3 — run health.** `check_sim_log` on the simulator log. Alive,
converged, settled? If `usable` is false, say so and stop. A number from a run
that did not converge is worse than none: it is plausible, and it will be
defended in a review.

**Tier 4 — measure.** `psf_summary` to see what the traces are called, then
`measure_ac`. Pass a spec if the user has one.

**Tier 5 — did it help?** `compare_measurements` against an earlier label if
one exists.

**Tier 6 — layout.** `read_drc` and `read_lvs`, once there is a layout. See
`/bf-drc`.

Pass `block="<lib>/<cell>"` to every check above. That is what builds the
ledger, and the ledger is what stops a result being quoted from a tier that
was never cleared:

```
verification_status("<lib>/<cell>")
```

It says how far the block is verified, what to run next, and flags any result
standing on an uncleared tier. Run it at the end and report what it says — it
is a more honest answer than a list of numbers that each looked fine.

A finding stays `open` until it is fixed, or until **the designer** accepts it
as deliberate. Record only what they actually said:

```
record_tier("<lib>/<cell>", "checks", "review", "accepted", "<their reason>")
```

When a tier fails: locate it, find the cause, report it, and fix at the
**lowest level that is wrong** — not the level that complained. Then resume
from that tier. `propose_sizing(goal="fix")` turns findings into changes.

Finish with a plain verdict: does it meet the spec, what is marginal, and what
you could not check.
