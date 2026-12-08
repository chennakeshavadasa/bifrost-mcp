# Transactions: edits that land together, in one call

An agent that resizes one half of a differential pair and then loses the link
leaves a circuit that looks finished and is broken. A transaction prevents
that: changes are staged on the laptop, shown to the designer, and land
together or not at all.

```
tx_begin("size", "agent_scratch", "ota_5t")   snapshot, read through the mirror
tx_stage("size", "M1", "w", "2.4u")           queued; nothing is written
tx_stage("size", "M2", "w", "2.4u")
tx_diff("size")                               before/after table for the designer
tx_commit("size", confirm=true)               all of them land, or none do
```

## One call (agent.il 1.5.0)

Before agent.il 1.5.0 a commit set each value with `ag_setParam`, which
checks and saves the cell, read it back, and checked and saved once more at
the end: two calls per change and one more, so 50 edits took 101 round
trips and 51 saves. Now the whole plan goes to Virtuoso as one call,
`ag_txCommit`, and the checks happen there.

```mermaid
sequenceDiagram
  participant L as Laptop (transaction.py)
  participant V as Virtuoso (agent.il)
  L->>L: check the plan: names, values, matched pairs
  L->>V: ag_txCommit(plan, number of changes)
  Note over L,V: a plan over 1,200 characters goes in parts (ag_txPlan),<br/>all sent together, in one round trip over the relay
  V->>V: refuse, writing nothing: MISSING, BAD, STALE or UNSAVED
  V->>V: set every value and run its CDF callback
  V->>V: read every value back, once all callbacks have run
  alt every value is the one asked for
    V->>V: schCheck, then one dbSave
    V-->>L: TX COMMITTED, with each value as read back
    L->>L: check each value again (verify.compare)
  else a value is not
    V->>V: put every value back, read each, save
    V-->>L: TX ROLLEDBACK, with which value and why
  end
```

Every value is read back after all the callbacks have run, because a later
callback can change an earlier value. The cell is saved once, at the end, so
a commit that fails part way never leaves a saved half.

## When Virtuoso writes nothing

| Answer | Meaning | What to do |
|---|---|---|
| `MISSING` | the plan has fewer changes than the commit says: a part was lost on the way | commit again (the transaction is still open) |
| `BAD` | an instance or CDF parameter in the plan does not exist | begin a new transaction |
| `STALE inst param then now` | a value is not what `tx_begin` saw: someone changed it since | begin a new transaction; writing over it, or putting the old value back after a failure, would undo their edit |
| `UNSAVED` | the cellview has edits that are not saved | save or discard them in Virtuoso, then commit again, so the one save carries only the plan |

The comparison for `STALE` is of the text Virtuoso prints for the value, the
same text `get_schematic` shows.

## When a value does not take

If a value read back is not the one asked for (a callback clamped it, or the
write did not take), every value is put back in reverse order and read again.
If all are back, the cell is saved, so it ends as it began (`clean: true`). If
one will not go back, nothing is saved: the files on disk still hold the cell
as it began, but the cellview open in Virtuoso does not (`MIXED`,
`clean: false`). Stop and tell the designer; the entries with status
`revert_failed` say which values to fix.

## One rule for "the value asked for"

Virtuoso and the laptop must agree on what counts as the value asked for.
Both use one rule: the same text, or the same number to within one part in a
million, where a number is digits, an exponent, at most one scale (`f p n u m
k meg g t`, as SPICE reads them) and a unit that carries no scale (`F`, `V`,
`Ohm` and so on). `2.4u`, `2.4e-06` and `2400n` are the same value. In
agent.il this is `ag_sameValue` and `ag_siNumber`; on the laptop it is
`verify.compare`. `tests/fake_ciw.py` ports the SKILL step by step, and
`tests/test_transaction.py` holds the port to `verify.parse_si` over 486
values and to `verify.compare` over every pair of 191 of them (36,481 pairs). Each value Virtuoso reports is still checked again on the
laptop; should the two ever disagree, the laptop's check wins and a second
call puts every value back.

## A plan that unmatches a pair

A plan that would leave a matched differential pair mismatched, where it
matches now, is refused before anything is sent, and `tx_diff` warns about it.
Stage the same change on the other device, or pass `allow_unmatched=true`
when the mismatch is meant (an offset trim, say). A pair that was already
mismatched is not held against the plan.

## A lost answer

If the link drops after the commit was sent, the transaction stays open, and
committing again is safe. If the first commit landed, Virtuoso refuses the
second as `STALE`, writes nothing, and shows the values it holds now; when
every one of them is the value asked for, the transaction reports itself
committed (`written: false`, "the earlier commit landed").

## Reverting

`tx_revert` puts the committed values back in one call too, with the values
the commit read back as the "before" values: if anyone changed one since the
commit, the revert is refused and nothing is put back.

## When it goes a change at a time

The commit sets and re-reads one change at a time, as before 1.5.0, when:

- the loaded agent.il has no `ag_txCommit` (an older one; the session
  remembers this until `load_skill` loads agent.il again);
- the compatibility record for this Virtuoso refuses `ag_txCommit` or
  `ag_txPlan` (`skill_selftest` found them not working);
- `revert_on_failure=false` (only that path can leave applied changes in
  place);
- a value holds a space, `;`, a quote, a backslash or a character that is
  not printable ASCII (an expression such as `wbase * 2`), which a plan
  cannot carry;
- `transactions.one_trip` is false.

The answer says which path it took (`how`: `one_trip` or `per_change`) and,
for the second, why (`one_trip_off`).

## Measured, on the stand-in

`benchmark/tasks/transactions.py` times one transaction on the benchmark's
stand-in Virtuoso, a made-up cell of 280 transistors, over the SKILL relay
with 20 ms of round trip added (`benchmark/REPORT.md`, section 8). The
commit, from the call to its answer, median of the runs:

| Changes | One call | A change at a time |
|---|---|---|
| 4 | 26.3 ms, 1 round trip, 1 save | 213 ms, 9 round trips, 5 saves |
| 50 | 27.7 ms, 1 round trip, 1 save | 2,325 ms, 101 round trips, 51 saves |
| 200 | 32.3 ms, 1 round trip (3 calls), 1 save | 9,218 ms, 401 round trips, 201 saves |

On loopback, 50 changes took 6.76 ms in one call and 153 ms a change at
a time. The stand-in answers at once and has no CDF callbacks, so
Virtuoso's own time to set each value, run its callback and save is not in
these times; a change at a time also saves the cell after every change.

## What has not been checked

Nothing here has run on a real Virtuoso; the tests run against the unit tests'
fake Virtuoso, which works `ag_txCommit` as agent.il writes it. Three things
need a real one (checklist 7v): that the value text `ag_getSch` prints is the
text the CDF holds (the `STALE` check rests on it), that `modifiedButNotSaved`
is set by an unsaved edit (`UNSAVED`), and how CDF callbacks behave when the
values are set one after another before any is read back.
`skill_selftest(behaviour=true)` has a check for this (`transaction`); where
it fails, tx_commit goes a change at a time on that release.
