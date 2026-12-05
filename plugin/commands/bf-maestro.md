---
description: Read and run a Maestro (ADE Assembler) setup the designer already has, instead of writing one
argument-hint: <library> <cell> [read|run]
---

Use the designer's existing bench for `$ARGUMENTS`.

When the setup already lives in a Maestro (ADE Assembler) view, use it. A
generated bench that duplicates one the designer already maintains is a second
thing to keep in sync and a second thing to be wrong.

## Read it first

```
maestro_read("<lib>", "<cell>")
```

Opens the view **read-only** and changes nothing: the tests, analyses, outputs
and corners it holds. Show the designer what you found, so they can confirm it
is the setup they meant.

## Run it

```
maestro_run("agent_scratch", "<cell>", confirm=true)
maestro_results("~/.bifrost/mae/agent_scratch_<cell>_maestro", spec={...}, block="...")
```

A run **saves a history into the view**, so it only runs in the scratch
library. Copy the cell there first with `copy_cell` — do not run it against
the designer's own view.

It runs in a separate batch Virtuoso, so the CIW and the designer's windows
stay usable throughout. Say that, because a designer who thinks their session
is about to be taken over will not let it start.

Report every output at every corner, Maestro's own pass/fail, and — with a
`spec` — the corners outside the designer's limits.

**A corner with no value is an evaluation error, not a pass.** Name it.
