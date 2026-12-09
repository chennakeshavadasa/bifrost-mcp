# Self-test: does this Virtuoso release run agent.il?

`agent.il` is written against Cadence's SKILL API, and that API moves between
releases: functions are added, retired, or change their arguments, and nothing
about a new release says which. A call that worked on the last release can
fail half way through a write on the next. So Bifrost checks the release it is
talking to, keeps the answer, and acts on it.

```mermaid
flowchart LR
  A[agent.il<br/>78 procedures] -->|read once| D[dependency map<br/>82 functions, 984 call sites]
  D --> L1[1. defined?<br/>fboundp, one call]
  D --> L2[2. documented arguments<br/>the release's SKILL Finder]
  D --> L3[3. behaviour, opt-in<br/>two cells in scratch]
  L1 --> R[(record for this release<br/>in the config)]
  L2 --> R
  L3 --> R
  R --> G{gate in Ciw.run}
  G -->|works| T[typed into the CIW]
  G -->|cannot work here| X[refused before typing,<br/>with what to do instead]
  R --> C[copy_cell: rebuild from<br/>a manifest if it cannot copy]
```

## The dependency map

`selftest.py` reads `agent.il` (strings and comments blanked first, so a word
in a message is never mistaken for a call) and finds:

- every procedure, nested ones included, and every function each calls;
- the 82 functions the release has to supply, from `car` to `schViewToView`,
  including the two that are named only in strings
  (`schViewToView(... "schSchemToPinList" "schPinListToSymbol")`);
- for each function, every procedure that needs it, directly or through
  another procedure (`schCreatePin` is needed by `ag_buildCell` and so by
  `ag_makeCell`), and the code that runs while `agent.il` loads;
- at each of the 984 call sites, how many arguments are passed. Three sites
  pass infix arithmetic (`width + 1`) and are not counted.

A call made only after checking `fboundp('name)` in the same procedure is
optional: the procedure copes without it, so its absence breaks nothing.

## The three checks

| | What it asks | Cost | What a bad answer means |
|---|---|---|---|
| 1. Defined | One SKILL call: for each function, `fboundp`, or an `autoload` property. | One CIW round trip | Not defined and not in this release's Finder: **missing**. Not defined but documented: it loads on demand. |
| 2. Documented arguments | One read-only `grep` of the SKILL Finder for the 82 entries; each syntax line is read for the argument counts it allows (`[ ]` optional, `{ a \| b }` one argument, `...` and `@rest` any number, `?key`). | One shell command | A call site outside the documented range is a **warning**: the syntax lines are written for people and read here by a heuristic. |
| 3. Behaviour (`behaviour=true`, `confirm=true`) | Builds `bf_selftest_<time>` in the scratch library from analogLib's `res` and `cap` with three pins and a symbol, reads it back, reads an instance, sets `r` and reads it back, copies the cell and compares the copy, checks, saves, reads the symbol, views, properties and hierarchy, reads `agent.il` back from disk, runs three calls in one (`ag_rqMany`, below), checks the cell and one instance against copies kept for a test session (`ag_schSync`, `ag_instSync`, each answer compared with a plain read), tests the change stamp, and commits in one call (below). 19 checks. | About three dozen CIW calls and up to about 20 s waiting for saved files to settle; two cells left in scratch | A check that **fails** marks the procedures it exercised as broken. One that ends in a link failure (a timeout, a dropped connection) has **no verdict** and marks nothing. |

The behaviour checks run first, so contexts they load are seen as defined by
the first check.

### The batch check

With agent.il 1.6.0 loaded, calls typed together go as one call
(`ag_rqMany`, `docs/protocol.md`). The **batch** check sends `1+2`,
`car(1)` and `strcat("a" "b")` in one: the answers must be `OK` with `3`,
`ERR` (the error kept to its own call) and `OK` with `"ab"`. Then a batch
that sets `bfBatchProbe` goes with its checksum one off: every call must come
back refused as corrupted, and `bfBatchProbe` must still be `nil`. A failure
marks `ag_rqMany` and `ag_join` broken, and calls are typed one at a time
again on that release. With an older agent.il loaded the check has no verdict.

### The mirror and change stamp checks

The schematic mirror (`docs/mirror.md`) keeps a copy of each schematic and
instance on the laptop and asks Virtuoso whether it changed. Two checks test
that on the release itself:

- **mirror**: under a test session's own key, `ag_schSync` and `ag_instSync`
  are asked to read the cell and instance `R0`. The first answer must send
  exactly what `ag_getSch` and `ag_getInst` send (`MIRROR changed 1 read`),
  the second must find them the same (`MIRROR same 1 read`). A failure marks
  both broken, and the mirror turns off: each read goes to Virtuoso as before.
- **stamp**: the change stamp lets a check answer "same" without reading the
  cell (from the view's file names, sizes and times, and the cellview's
  unsaved-changes flag). The check first waits, for the settle time and four
  seconds more, until `ag_stampInfo` reports the stamp in use. If it never is
  (a function it needs is missing, the open cellview could not be found, the
  files did not settle), there is **no verdict**: checks read the cell anyway.
  Then `ag_stampSelfTest` sets `r` to 3k without saving: `modifiedButNotSaved`
  must be set and the stamp must be off; it saves, and the flag must clear.
  Two checks of the cell follow; the second must answer from the stamp
  (`MIRROR same 1 stamp`). Last, `set_param` saves `r=4k`, and once the files
  settle the next check must read and send it (`MIRROR changed 2 read` with
  `r=4k`). A failure marks `ag_viewStamp` and the stamp's other procedures
  broken. The mirror stays on but asks for a read at every check, and
  `bifrost_status` gives the reason as `schematic_mirror.stamp_off_reason`.

Passing does not prove the stamp safe against everything another program can
do to the files; `docs/mirror.md` lists what it cannot see.

### The transaction check

`tx_commit` sends its whole plan as one call (`ag_txCommit`,
`docs/transactions.md`). The **transaction** check works it on the test cell:

- `ag_sameValue` is asked about ten pairs of values (`1.2u` and `1.2e-06`,
  `1.2u` and `1.3u`, `5` and `5V`, and so on) and must answer as the laptop's
  `verify.compare` does, pair by pair;
- after `check_and_save`, `R0`'s `r` and `C0`'s `c` are committed together in
  two parts (`ag_txPlan` carries the first): the answer must be `TX
  COMMITTED` and `saved`, and the values `ag_getSch` then prints must be the
  ones the commit read back (the `STALE` check rests on that);
- a plan made against a value the cell does not hold must be refused (`STALE`)
  and write nothing;
- a commit whose last value is counted as not taken (`failLast`, for this
  check only) must put both values back and save;
- and one more commit must put the values back as the cell began.

A failure marks `ag_txCommit`, `ag_txPlan` and the procedures under them
broken, and `tx_commit` then sets and re-reads one change at a time on that
release. An `UNSAVED` refusal, after `check_and_save`, has no verdict.

## The record

One record per release, keyed by the exact `getVersion()` string, saved in the
config under `compat`. It holds each function's status (`defined`, `autoload`,
`documented`, `missing`, `undefined` when there was no Finder to ask,
`unchecked`), its documented syntax and the call sites that disagree with it,
and the behaviour checks with the `agent.il` hash they ran with. A quick
re-check without `behaviour` keeps the earlier behaviour evidence for the same
`agent.il`.

From the record, each procedure gets a standing:

| state | meaning |
|---|---|
| works | its behaviour check passed with this `agent.il` |
| untested | everything it needs is defined; it was not exercised |
| at_risk | something is unsettled: a function only documented or not checked, an argument count the documentation disputes, a check made with another `agent.il` |
| broken | a function it needs is missing, or its behaviour check failed with this `agent.il` |

Only strong evidence makes a procedure broken. A heuristic disagreement, a
function the release could not be asked about, or an old result is a risk, not
a refusal.

## The gate

`Ciw.run` asks the record before typing anything. A call to a broken procedure,
or a direct call of a missing function, is refused with `[skill_unsupported]`,
the reason, and what to do instead. The gate learns the release by itself: at
the first call of an `agent.il` procedure in a session, once any record has
been saved, it asks `ag_version_info()` once and takes up that release's
record. Loading `agent.il` again forgets it, since it may be another Virtuoso.
A release with no record is not gated; `virtuoso_version` says so and suggests
`skill_selftest`.

`safety.skill_gate = false` lets every call through, for a designer who wants
to try one anyway.

## copy_cell's other road

`dbCopyCellView` is the call most likely to differ between releases. Where the
record says `ag_copyCell` is broken, or a copy comes back `schematic: FAILED`,
`copy_cell` rebuilds the copy instead: it reads the schematic, writes the
manifest that rebuilds it (`manifest_from_schematic`), builds it with
`ag_makeCell`, reads it back and compares it with the original terminal by
terminal. Devices, parameters, connections and pins are the original's; the
drawing is new (positions, wire routes and notes are not carried), and the
result says so.

## Running it

- From the agent: `skill_selftest()`, or `/bf-selftest` in Claude Code and
  Gemini CLI. `skill_compat()` reads the saved record without calling
  Virtuoso.
- From a shell on the machine that reaches the design server, with `agent.il`
  loaded: `bifrost selftest` (`--behaviour` to run the writing checks,
  `--json` for the whole report). Exit 0 when nothing is broken, 1 when
  something is (the record is saved either way), 2 when it could not run.

Run it on each new release and after a Bifrost update.

## What it cannot tell

- It has not yet run against a real Virtuoso. The checks are tested against a
  fake that answers as Virtuoso would, and the SKILL it sends is checked for
  balance and length; `docs/manual-test-checklist.md` section 7r is the
  script for the first real run (7u for the mirror and the change stamp).
- Whether `fboundp` sees a function in a context that has not loaded yet
  depends on the release. A function that is not defined but is documented is
  therefore treated as loading on demand, not as missing.
- A function whose arguments changed meaning but not number passes the second
  check; only the behaviour checks catch that.
