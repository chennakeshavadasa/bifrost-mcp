# The schematic mirror: reads answered on the laptop

Every tool that reasons about a circuit (`get_schematic`, `analyse_circuit`,
`review_schematic`, `topology_options`, `small_signal` and the rest) starts by
reading the cell whole, and an agent reviewing one cell reads it again and
again; `get_instance` reads every CDF parameter of one instance, often more
than once. Each of those reads used to be a call to Virtuoso: over VNC a typed
call and a page read for every 40 lines, over the SKILL relay a round trip
carrying the whole answer. The mirror keeps each cell and instance Bifrost
reads and answers a read from that copy while it can be trusted. When it
cannot, one short call checks the copy against Virtuoso, and only what changed
comes back whole.

```mermaid
sequenceDiagram
    participant A as Agent
    participant B as Bifrost (laptop)
    participant V as Virtuoso (agent.il)
    A->>B: get_schematic(demo_lib, ota_5t)
    B->>V: ag_schSync(key, demo_lib, ota_5t, schematic, 0)
    V-->>B: MIRROR changed 1 read, then every line of the cell
    Note over B,V: both keep the lines as version 1
    A->>B: analyse_circuit(demo_lib, ota_5t), 4 s later
    B-->>A: from the copy, no call (checked 4 s ago)
    A->>B: review_schematic(demo_lib, ota_5t), 12 s later
    B->>V: ag_schSync(key, demo_lib, ota_5t, schematic, 1)
    Note over V: the change stamp: the view's files are as they were,<br/>no unsaved changes, so the cell is not read
    V-->>B: MIRROR same 1 stamp (one line)
```

## When a read comes from the copy

All three must hold:

- its last check against Virtuoso is less than `mirror.trust_s` seconds old
  (10 by default);
- no tool that could change a design has run since. Only the tools in
  `server.MIRROR_KEEPS` leave the copies trusted: reads of the design,
  analysis on the laptop, status and screenshots. Every other tool, a write,
  `skill_run`, `skill_batch` and `shell_run` included, ends the trust in
  every copy before it runs and again after, so the agent sees its own
  changes, and anything such a tool may have changed, at its next read.
  Inside a tool, any SKILL call but a known read (`mirror.READS`) ends the
  trust as it is sent, so a tool that writes a cell and reads it again
  (`skill_selftest` does) reads the change;
- the read did not ask for `fresh=true`.

Otherwise the read checks first. Every answer carries a `mirror` field:
`"answer": "copy"` (no call), `"same"` (checked now, unchanged) or `"read"`
(it came whole: the first read, or it changed), with the copy's version, how
many seconds ago it was checked and, for a check, `checked_by`: `"stamp"` or
`"read"`.

Instances (`get_instance`, agent.il 1.4.0) are kept the same way, each under
its library, cell, view and instance name, checked by `ag_instSync`. A copy
of an instance and a copy of its cell are separate: each is checked on its
own. Writes through Bifrost (`set_param` reads its result back with
`ag_getInst` directly) never use a copy.

## How Virtuoso checks: the change stamp, or a read

A check sends the version the laptop holds. Virtuoso answers it in one of
two ways (agent.il `ag_mirrorCheck`):

- **by the change stamp**, without reading the cell: the view's files (their
  names, sizes and modification times) are what they were when the copy was
  last compared, and nothing in memory can differ from them. One line comes
  back, `MIRROR same N stamp`.
- **by reading**: Virtuoso reads the cell exactly as `ag_getSch` does (or the
  instance as `ag_getInst` does) and compares the text with its copy:
  `MIRROR same N read`, or `MIRROR changed N+1 read` and every line.

```mermaid
flowchart TD
  Q["check: version N, mode"] --> M{"mode is read?"}
  M -->|yes| R["read the cell, compare the text"]
  M -->|no| H{"copy at version N<br/>holds a stamp?"}
  H -->|no| R
  H -->|yes| S{"stamp now = held stamp?<br/>no unsaved changes,<br/>newest file 5 s old"}
  S -->|no| R
  S -->|yes| O{"open in Virtuoso?"}
  O -->|no| SAME["MIRROR same N stamp<br/>(the cell is not read)"]
  O -->|yes| D{"what is open known<br/>to equal the disk?"}
  D -->|yes| SAME
  D -->|no| R
  R --> E{"text equal?"}
  E -->|yes| SR["MIRROR same N read"]
  E -->|no| CH["MIRROR changed N+1 read,<br/>then every line"]
```

The stamp (`ag_viewStamp`) is nil, so the check reads, whenever any of
these does not hold:

1. The cellview has no unsaved changes (`modifiedButNotSaved` is nil). The
   files do not show an edit that is only in memory.
2. The newest file in the view's directory is at least `ag_stampSettle`
   (5) seconds old by Virtuoso's clock. File times count whole seconds, so a
   save in the same second as the last stamp could leave it unchanged; a
   settled stamp differs from that of any later save.
3. Whether the cellview is open can be told, and the lookup has been shown
   to work: the first cellview Bifrost opened was found by it
   (`ag_openProof`).
4. If it is open, what is open is known to equal the disk at this stamp
   (`ag_diskStamp`): Virtuoso loaded it from disk during a check, or Bifrost
   saved it (`set_param`, `check_and_save`, `copy_cell`'s destination). A
   stamp that changed while it was open clears that knowledge: the files may
   have been written by another program while memory kept the old cell.

The stamp reads only sizes and times; it never opens, locks or writes a
design file. Edit lock files (`cdslck`) are left out of it.

### When the laptop asks for a read anyway

The laptop sends mode `read` (and Virtuoso reads whatever the stamp says):

- on `fresh=true`;
- when the copy was last compared in full `mirror.stamp_s` (60) seconds ago
  or more, so anything the stamp cannot see (below) shows within a minute;
- when the stamp is not confirmed on this Virtuoso: by default
  (`mirror.stamp_needs_selftest`), until `skill_selftest(behaviour=true,
  confirm=true)` has passed its stamp check on this release with the loaded
  agent.il; or when a failed check refuses it. `status()` says why under
  `schematic_mirror.stamp_off_reason`.

An agent.il 1.3.0 answers without saying how it checked and always reads;
the laptop sends a mode only to one that has said (1.4.0 on).

## What is confirmed and what is not

The stamp rests on SKILL that has not all been confirmed. What we could read
of the IC23.1 reference documents `ddGetObjReadPath`, `getDirFiles`,
`fileTimeModified` (whole seconds), `fileLength`, `getCurrentTime`, and the
open-cellview lookups `dbFindOpenCellViewByName` and `dbGetOpenCellViews`.
Two pieces were not found there:

| piece | used for | if it is missing or wrong |
|---|---|---|
| `stringToTime` | the age of the newest file (rule 2) | missing: the stamp is off (`fboundp`). Wrong: the self-test's stamp check fails or gives no verdict. |
| `modifiedButNotSaved` | unsaved changes (rule 1) | the self-test makes an unsaved change and requires the flag to be set and the stamp to be off. Until that passes on the release, the stamp is not used. |
| `ddGetObjReadPath` of a view | the view's directory | if it does not give a directory, no files are listed and the stamp is off. |

So no single SKILL call was found that gives a change counter; the stamp is
the files' sizes and times together with the unsaved-changes flag, and it is
used only where the self-test has seen it work. A real Virtuoso session
should still walk checklist 7u, which checks each piece by hand.

## What it does not see

- A change the designer makes in Virtuoso shows at the next check, not when
  it is made: an answer from the copy can be up to `trust_s` seconds behind,
  and says by how much. When the designer says they changed a cell, read it
  with `fresh=true`. Set `mirror.trust_s` to 0 to check every read.
- The stamp's limits, each shown within `mirror.stamp_s` (60 s) by the next
  full comparison, and at once by `fresh=true`:
  - a change that the view's own files do not show: new CDF defaults of a
    master, a master's symbol, a library's attached technology;
  - another program that ignores Bifrost's edit lock and writes the files in
    the same second as Bifrost's own save, at the same size. This is the one
    failure the rule model below finds;
  - the file server's clock more than 5 s behind Virtuoso's, Virtuoso's
    local time read back an hour off (the hour the clocks go back), or files
    restored with their old sizes and times while the cell is open;
  - an undo back to the saved state, if Virtuoso then clears the
    unsaved-changes flag: the stamp answers "same", which holds for the
    circuit, and the next full comparison reports any reordering of its
    lines as a change.
- Where the stamp gives nothing, every check reads, as before: a cell the
  designer already had open when Bifrost first read it, until Bifrost saves
  it or it is closed; and a cell the designer saved while it stays open (their save cannot be
  told from another program's write). The stamp helps most for cells that are
  not open in Virtuoso and for cells Bifrost itself saved last.
- A cell or instance longer than 20 pages (800 lines) is answered as before
  and not kept.

## Why it can be trusted

- A read compares the text, not a checksum of it, so a check that reads
  cannot miss a change.
- The stamp's rules are checked against a model: `tests/test_stamp_rules.py`
  transcribes `ag_viewStamp`, `ag_markSaved` and `ag_mirrorCheck` into Python
  and runs 5,000 random histories of one cellview (the designer edits,
  saves, discards; another program writes; a refresh from disk; Bifrost
  saves; time passes in steps from 0.1 s to 7 s; checks, some asking for a
  read). No stamp answer is stale. Dropping any one of the unsaved-changes
  rule, the settle time or the open-equals-disk rule gives stale answers.
  The only failure it finds is the same-second write named above, pinned by
  `test_the_one_known_limit`. A test checks that the transcribed lines are
  still in agent.il.
- Each Bifrost session keeps its own copies in Virtuoso under a random key,
  so two agents on one Virtuoso do not mix up versions, and a restarted
  Virtuoso has none: its first answer is the whole cell.
- A check whose answer did not arrive (a timeout, a lost relay answer) drops
  the laptop's copy, since Virtuoso may have moved its own copy on; the next
  check asks for the whole cell.
- Only exact reads are kept, never OCR.
- An agent.il older than 1.3.0, a compatibility record that refuses
  `ag_schSync`, or an `ag_schSync` that fails on this release turns the
  mirror off for the session, and reads go to `ag_getSch` as before; the same
  for `ag_instSync` turns off only the mirroring of instances. `load_skill`
  tries again.

Virtuoso holds one copy of each cell and instance read, per session: its
lines, about the size of the answer, and its stamp.

## Settings

| setting | default | what it is |
|---|---|---|
| `mirror.enabled` | `true` | Off sends every read to `ag_getSch` (`ag_getInst`), as before the mirror. |
| `mirror.trust_s` | `10.0` | Seconds a check is trusted for; 0 checks every read. |
| `mirror.stamp_s` | `60.0` | Seconds a copy may be confirmed by the stamp alone since the last full comparison; 0 turns the stamp off. |
| `mirror.stamp_needs_selftest` | `true` | Use the stamp only where `skill_selftest`'s stamp check passed on this release with this agent.il. False uses it wherever agent.il can work it out (until a failed check refuses it): only for a release checked by hand. |

`status()` reports it under `schematic_mirror`: whether it is on (and why
not), whether instances are mirrored, why the stamp is off if it is, the
copies it holds, how reads were answered (`answers`, `instance_answers`) and
how checks were decided (`checked_by`: stamp or read).

## What is tested

`tests/test_mirror.py` runs the mirror against the unit tests' fake Virtuoso
(`tests/fake_ciw.py`), whose `ag_schSync` and `ag_instSync` follow agent.il's,
with the answer lines taken from agent.il itself: a second read makes no
call; after the window one call checks and its answer is one line; a change
made in the fake Virtuoso shows at the next check; `fresh`; the trust ended
by a tool that is not a read; a failed check; an agent.il without
`ag_schSync`, or 1.3.0 without modes; a cell that cannot be opened; a
three-page cell checked in one page; each session's own copies; instances
kept, changed, missing, and turned off alone; a stamp answer that reads
nothing in Virtuoso; `stamp_s`; the stamp waiting for the self-test, and in
use once it passed with this agent.il; a record that refuses it. The
self-test's mirror and stamp checks (`docs/selftest.md`) are tested against
fakes whose stamp works, is blind to unsaved changes, hides a saved change,
or is not in use.

Not yet run against a real Virtuoso: checklist section 7u.

## What it saved, measured

`benchmark/tasks/mirror.py` times a scripted review against the stand-in
Virtuoso (`benchmark/REPORT.md`, section 7): 30 turns, three reads of a
20 kB cell in each, the designer changing and saving the cell before
turn 16. Over a 20 ms round trip the 90 reads took 659 ms with the mirror,
2,095 ms without it and 1,947 ms with every read checked
(`mirror.trust_s = 0`): a read from the copy took 0.010 ms, a check 21.7 ms
and a read of the whole cell 23.1 ms. The stand-in also counted its own
reads of the cell. With the change stamp confirmed, Virtuoso read it 16
times in the review (the first read, the read after the change, and a full
comparison at least once a minute), against 30 with the stamp not confirmed
and 90 with the mirror off; with every read checked, 16 against 90. The same
review of one instance with 60 parameters took 661 ms with the mirror and
2,056 ms without it, and Virtuoso read the instance 16 times against 90.

So the time saved comes from the reads inside the trust window, and the
stamp saves Virtuoso's own reads. The stand-in answers at once, so the time
those reads take in Virtuoso is not in these numbers, and how long it is on
a real design was not measured. The stand-in's stamp is its edit count: the
best case, a cell never open with unsaved changes whose files have settled
by the next check.
