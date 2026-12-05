---
description: Propose device changes for a goal, show the trade-off, and apply them as one transaction
argument-hint: "<library> <cell> <goal: gain|bandwidth|noise|matching|headroom|power|fix>"
---

Work out what to change in `$ARGUMENTS`.

0. If the block has a spec but **no topology yet**, stop and use `/bf-topology`
   first. Sizing a structure that cannot meet a hard limit is effort spent on
   an answer that was ruled out before it started.
1. `analyse_circuit` and `review_schematic` first, so you are reasoning about a
   circuit rather than a netlist.
2. `propose_sizing` with the goal given above.
3. Present each proposal with **what gets worse**. That part is not optional:
   in analog design nothing improves alone, and a proposal without its cost is
   advice the designer cannot use. Say that these are first-order scalings,
   sublinear in a deep-submicron node, and need simulating.

If the goal is a genuine trade rather than a fix, offer `plan_sweep` and
explain that the Pareto front shows which options are real choices.

For a number that has to be right rather than directionally better — an input
pair's gm, a mirror's current density — a textbook scaling is not a
deep-submicron process. Use `/bf-gmid` to size from a table characterised on
the designer's own models instead.

**Then stop and ask** before changing anything.

When the user agrees:

- `copy_cell` into the scratch library first if the cell is not already there
- `tx_begin`, `tx_stage` each change, `tx_diff`, and **show the diff** before
  committing
- `tx_commit(confirm=true)`
- Read the `verification` on every write. `MISMATCH` means the database does
  not hold what you asked for — do not report the change as made.
- If the commit returns `clean: false`, **stop**: the cell is in a mixed state
  and needs a person.

Finish by saying what changed and that it now needs simulating.
