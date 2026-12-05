---
description: Export a reviewable record of everything this session did, plus a replayable SKILL script
argument-hint: "[output directory]"
---

Produce the session record$ARGUMENTS.

1. `audit_report()` — read it yourself first.
2. `audit_export()` into the directory given above, or `~/.bifrost/audit`.

Then summarise for the designer, in their terms:

- **what changed** — every write, with its before and after value and whether
  it verified
- **why** — the reason recorded against each decision
- **on what evidence** — which numbers came from which result file
- **what could not be confirmed** — anything marked `unverified`, any
  transaction that did not come back clean, anything read via OCR

Point them at the replay script and say what it is: the same changes as plain
SKILL, one call per line, each with its previous value in a comment, so the
work can be reviewed, reproduced or undone by someone who does not have this
tool.

Show them the record, not a transcript.
