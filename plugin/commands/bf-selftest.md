---
description: Check agent.il against the running Virtuoso release and record what works there
argument-hint: "[behaviour]"
---

Run Bifrost's self-test against the Virtuoso that is connected now$ARGUMENTS.

Bifrost's SKILL layer depends on Cadence functions that come and go between
releases. The self-test finds out which ones this release has, keeps the
answer for it, and from then on refuses up front any call that cannot work
here (with what to do instead).

1. `virtuoso_version`, so you can say which release this is.
2. `skill_selftest()`. This is read-only: one call asks Virtuoso which of the
   functions agent.il needs are defined, and the release's SKILL Finder is
   read for their documented arguments. Takes under a minute.
3. If the user asked for `behaviour`, or this is a new release and they agree
   when asked: say plainly that it builds two small cells (a resistor and a
   capacitor, with three pins and a symbol) in the scratch library, sets a
   parameter, copies the cell, checks and saves, and leaves both cells there
   because Bifrost never deletes. Then `skill_selftest(behaviour=true,
   confirm=true)`.

Report from the result:

- **Broken here:** each procedure under `broken`, why, and what Bifrost does
  instead. `copy_cell` switches by itself to rebuilding from a manifest.
- **At risk:** anything listed as at risk, and any argument warnings. These
  are not refused. Suggest the behaviour run if it has not been done.
- **Behaviour:** which checks passed, failed or had no verdict. "No verdict"
  means the link failed, not Virtuoso; run it again.
- Where the probe cells are, if any were made.

Later, `skill_compat()` shows the saved record for this release without
running anything.

Never turn the gate off (`safety.skill_gate`) on your own. If the designer
wants to try a refused call anyway, explain the reason first and let them
decide.
