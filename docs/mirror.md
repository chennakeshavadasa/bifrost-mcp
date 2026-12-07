# The schematic mirror: reads answered on the laptop

Every tool that reasons about a circuit (`get_schematic`, `analyse_circuit`,
`review_schematic`, `topology_options`, `small_signal` and the rest) starts by
reading the cell whole, and an agent reviewing one cell reads it again and
again. Each of those reads used to be a call to Virtuoso: over VNC a typed
call and a page read for every 40 lines, over the SKILL relay a round trip
carrying the whole cell. The mirror keeps each cell Bifrost reads and answers
a read from that copy while it can be trusted. When it cannot, one short call
checks the copy against Virtuoso, and only a cell that changed comes back
whole.

```mermaid
sequenceDiagram
    participant A as Agent
    participant B as Bifrost (laptop)
    participant V as Virtuoso (agent.il)
    A->>B: get_schematic(demo_lib, ota_5t)
    B->>V: ag_schSync(key, demo_lib, ota_5t, schematic, 0)
    V-->>B: MIRROR changed 1, then every line of the cell
    Note over B,V: both keep the lines as version 1
    A->>B: analyse_circuit(demo_lib, ota_5t), 4 s later
    B-->>A: from the copy, no call (checked 4 s ago)
    A->>B: review_schematic(demo_lib, ota_5t), 12 s later
    B->>V: ag_schSync(key, demo_lib, ota_5t, schematic, 1)
    Note over V: reads the cell again, compares the text with version 1
    V-->>B: MIRROR same 1 (one line)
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
  changes, and anything such a tool may have changed, at its next read;
- the read did not ask for `fresh=true`.

Otherwise the read checks first. Every answer carries a `mirror` field:
`"answer": "copy"` (no call), `"same"` (checked now, unchanged) or `"read"`
(the cell came whole: the first read, or it changed), with the copy's version
and how many seconds ago it was checked.

## What a check costs

Virtuoso reads the cell exactly as `ag_getSch` does (both go through
`ag_schLines`) and compares the lines with the copy it kept for this session.
What is saved is sending back what the laptop already has:

- over VNC, one typed call and one page read, instead of a page for every 40
  lines of the cell;
- over the SKILL relay, a one-line answer instead of the whole cell, in the
  same single round trip.

A read inside the trust window costs no call at all.

## What it does not see

- A change the designer makes in Virtuoso shows at the next check, not when
  it is made: an answer from the copy can be up to `trust_s` seconds behind,
  and says by how much. When the designer says they changed a cell, read it
  with `fresh=true`. Set `mirror.trust_s` to 0 to check every read.
- `get_instance` (every CDF parameter of one instance) is not mirrored; it
  reads Virtuoso each time.
- A cell longer than 20 pages (800 lines) is answered as before and not kept.

## Why it can be trusted

- The text is compared, not a checksum of it, so a check cannot miss a
  change.
- Each Bifrost session keeps its own copies in Virtuoso under a random key,
  so two agents on one Virtuoso do not mix up versions, and a restarted
  Virtuoso has none: its first answer is the whole cell.
- A check whose answer did not arrive (a timeout, a lost relay answer) drops
  the laptop's copy, since Virtuoso may have moved its own copy on; the next
  check asks for the whole cell.
- Only exact reads are kept, never OCR.
- An agent.il older than 1.3.0, a compatibility record that refuses
  `ag_schSync`, or an `ag_schSync` that fails on this release turns the
  mirror off for the session, and reads go to `ag_getSch` as before.
  `load_skill` tries it again.

Virtuoso holds one copy of each cell read, per session: its lines, about the
size of the answer.

## Settings

| setting | default | what it is |
|---|---|---|
| `mirror.enabled` | `true` | Off sends every read to `ag_getSch`, as before the mirror. |
| `mirror.trust_s` | `10.0` | Seconds a check is trusted for; 0 checks every read. |

`status()` reports it under `schematic_mirror`: whether it is on (and why not,
if it is off), how many copies it holds and how reads were answered.

## What is tested

`tests/test_mirror.py` runs the mirror against the unit tests' fake Virtuoso
(`tests/fake_ciw.py`), whose `ag_schSync` follows agent.il's, with the answer
lines taken from agent.il itself: a second read makes no call; after the
window one call checks and its answer is one line; a change made in the fake
Virtuoso shows at the next check; `fresh`; the trust ended by a tool that is
not a read; a failed check; an agent.il without `ag_schSync`; a cell that
cannot be opened; a three-page cell checked in one page; each session's own
copies. Not yet run against a real Virtuoso: checklist section 7u.

## What it saved, measured

`benchmark/tasks/mirror.py` times a scripted review against the stand-in
Virtuoso (`benchmark/REPORT.md`, section 7): 30 turns, three reads of a
20 kB cell in each, the designer changing the cell before turn 16. Over a
20 ms round trip the 90 reads took 726 ms with the mirror, 2,336 ms without
it and 2,199 ms with every read checked (`mirror.trust_s = 0`): a read from
the copy took 0.017 ms, a check 23.8 ms and a read of the whole cell
25.8 ms. So the saving comes from the reads inside the trust window; when
every read is a check, only the transfer is saved. The stand-in answers at
once, so Virtuoso's own time to read the cell, which a check pays as a read
does, is not in these numbers.
