---
description: Run Calibre DRC and LVS with the designer's deck and report what actually failed
argument-hint: <library> <cell> [drc|lvs|both]
---

Run physical verification on `$ARGUMENTS`.

The deck, its switches, the layer map and the directory holding Virtuoso's
`cds.lib` are the **designer's**. Ask for each one. Never guess a path, and
never write a deck path into the repository — a PDK deck path is PDK data.

```
drc_run("<lib>", "<cell>", "<their DRC deck>", confirm=true)
read_drc("~/.bifrost/pv/<lib>_<cell>_drc", block="<lib>/<cell>")

lvs_run("<lib>", "<cell>", "<their LVS deck>", confirm=true)
read_lvs("~/.bifrost/pv/<lib>_<cell>_lvs", block="<lib>/<cell>")
```

Each runs in the background. A read before it has finished says so — wait
rather than reporting an empty result as clean.

**A deck that did not compile is not a clean DRC run. A stream-out that wrote
nothing is not a clean DRC run.** Both produce a result file with no
violations in it, and both mean the check did not happen. Say what the log
says instead of what the violation count says.

For DRC, report rules with violations worst first, with the count for each.
For LVS, report `CORRECT` or `INCORRECT` plus the object counts and the
discrepancies — a net count that differs by one is usually the whole story.

A waiver is the designer's and is recorded as theirs:

```
record_tier("<lib>/<cell>", "layout", "drc", "accepted", "<their reason>")
```

Only Calibre's formats are written. If the designer uses PVS or Pegasus, say
so plainly rather than attempting a translation that has never been tested.
