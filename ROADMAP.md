# Bifrost 2: the leap

Bifrost lets an outside AI agent work inside Cadence Virtuoso on a remote
design server: over SSH where it is open, and through the VNC desktop where
nothing else gets in. This is the plan to get 200× to 2000× ahead of
virtuoso-bridge-lite and skillbridge on the work an agent actually does, and
to prove it. Every number below says whether it was measured or is a target.

## Where we stand

Measured, over a 20 ms round trip, against a stand-in Virtuoso
(`benchmark/REPORT.md`, section 5; the run of 2026-12-06 18:40 at 8da6d9a):

| | Bifrost | virtuoso-bridge-lite | skillbridge |
|---|---|---|---|
| Open the SKILL path, first call | 267 ms | 1,683 ms | 324 ms |
| A short SKILL call | 22.6 ms | 87.8 ms | 22.0 ms |
| A SKILL call returning 1 MB | 38.6 ms | 361 ms | 54.8 ms |

- Per call, Bifrost is 4× to 9× ahead of virtuoso-bridge-lite. Against
  skillbridge it is ahead at opening, 0.7 ms behind at a short call and
  3.3 ms behind with a 100 kB answer; with 1 MB there is no clear winner
  (skillbridge's times fell into two groups, its quick ones faster than
  Bifrost's median). That is near the end of the road: one round trip is
  20 ms and a short call takes 22.6. Nobody will ever be 200× faster per
  call, us included.
- Where only a VNC desktop reaches the server, neither of the others connects
  at all. Where SSH is closed but the network is open, skillbridge cannot
  connect (it listens on localhost only); virtuoso-bridge-lite can, with its
  daemon set to listen on the network. Reviewing a cell there over 20 ms,
  one call at a time: Bifrost through its TCP relay 213 ms,
  virtuoso-bridge-lite 410 ms (section 6 of the report, task 5).
- Whole tasks, measured (section 6 of the report): each at its best,
  Bifrost and skillbridge finished every task within about 7 ms of each
  other, and virtuoso-bridge-lite took about 4× as long. That is the
  baseline the layers below have to multiply.
- So the leap has to come from the task: how many round trips, model turns
  and simulations a job needs. Architecture decides those.

## Five layers whose gains multiply

Today Bifrost is a very good remote control: the agent asks, Bifrost does
one thing, the agent reads the answer and thinks again. Bifrost 2 is a
design engine the agent supervises. Each layer removes a different
bottleneck, so their gains multiply instead of adding up.

**1. A design mirror (removes round trips for reads).** The cells the agent
works on are kept on the laptop too, versioned and checked against
Virtuoso. Reads and analysis are answered locally; only changes travel.
Target: a read in under 0.1 ms instead of 85.4 (virtuoso-bridge-lite), about
1000×. Today `get_schematic` already reads a whole cell in one call, byte
exact, and `analyse_circuit` and `review_schematic` run on the laptop.

**2. One-trip transactions (removes round trips for writes).** An edit plan
is checked against the mirror (matching, connectivity, names), then
committed as one SKILL program that writes, reads back and rolls back on any
mismatch. Target: 50 edits in one round trip instead of 50, about 20× to
50×. Built 2026-12-08 (agent.il 1.5.0, `docs/transactions.md`): `tx_commit`
sends the plan as one call, refused unless nothing changed since `tx_begin`,
with every value read back and one save, or every value put back; a plan
that would unmatch a matched pair is refused. Measured on the benchmark's
stand-in (`benchmark/REPORT.md`, section 8): 50 changes over a 20 ms round
trip committed in 27.7 ms in one round trip and one save, against 2,325 ms,
101 round trips and 51 saves a change at a time (84×). Not yet run on a
real Virtuoso.

**3. Missions (removes model turns).** The agent gives the spec, the knobs
and a budget once. Bifrost runs size, simulate, measure, step and verify by
itself, on the farm, and comes back with a proposal or a question. Stepped
by the agent, the optimisers (`bo_*`, `optimise_*`, `high_sigma_*`) take two
or three tool calls a round, so about 47 model turns for one median Bayesian
run. Target: 2. Built 2026-12-09 for sizing (`mission_start`,
`mission_status`, `mission_continue`, `mission_stop`; `docs/missions.md`):
the Bayesian and pattern engines run every round on a thread, stop at
checkpoints to ask (the budget spent short of the spec, failing rounds, a
long licence wait) and end in a proposal or a question, with the best point
run at every corner if asked. Two calls: the start, and one status call that
waits. Measured on SKY130 with ngspice (`benchmark/REPORT.md`, section 9):
over five seeds a mission chose the same points as the rounds stepped by
hand, took a median 11.1 s against 9.7 s, and needed 2 tool calls against
62. Raced through the stand-in over SSH (section 10): over a 20 ms round
trip a mission took 17.4 s, stepping by hand 15.8 s with a perfect wait,
and an agent on virtuoso-bridge-lite or skillbridge would make 76 tool
calls. High-sigma estimates go the same way (`high_sigma_mission`: one estimate
per corner, all in the same rounds), tested on formulas with exact answers, not
yet on a simulator. Not yet: rounds on the farm, a real Virtuoso.

**4. A simulation economy (removes simulations and waiting).** Surrogates,
warm starts, high-sigma sampling and the farm, joined up, plus running the
simulations the agent will most likely ask for next while it is still
thinking. Most of the pieces exist but are not connected.

**5. A design memory (removes repeated work).** Every simulation and every
accepted change is kept on site and used to start the next design, so each
similar block costs less than the last. It never leaves the site, so it is
safe under NDA; code can be copied, a team's history cannot. Today the
journal records every call; the reuse is to be built and measured.

## How they multiply: three tasks

1. **Review a 200-device cell over a 30-turn session** (reads). With
   virtuoso-bridge-lite, about 300 reads at 87.8 ms: 26 s spent waiting on
   the bridge. With the mirror: one sync (a 1 MB answer took 38.6 ms,
   measured) and 300 local reads (target under 0.1 ms each): about 0.07 s,
   about 400×.
2. **Size an OTA to its spec at least power** (model turns). Measured on the
   SKY130 5T OTA: Bayesian optimisation ran 103 simulations in 23.5 rounds,
   18.3 s of compute with no agent. Driven by an agent, those rounds are
   about 47 model turns: 4 to 8 minutes more at an assumed 5 to 10 s a turn,
   253 to 488 s in all. As a mission, 2 turns: 28 to 38 s. About 9× to 13× in
   wall time, and 47 model calls to pay for become 2.
3. **Prove a 5-sigma failure rate at 5 corners** (simulations). Plain Monte
   Carlo, which needs nothing but a bridge, needs about 1.3 billion
   simulations per corner for the same precision (computed in the report): it
   cannot be done. High-sigma sampling needed 2,270 (measured, on formulas
   with exact answers): about 11,400 for 5 corners, about 2.5 minutes on 8
   farm hosts at an assumed 0.1 s a simulation. That is more than 500,000×
   fewer simulations. Race task 4 showed it on SKY130 with ngspice: 12,120
   to 12,620 simulations for the five corners, every estimate within 8.5 %
   of a reference computed apart, where plain Monte Carlo would need about
   44 billion (computed; `benchmark/REPORT.md` section 11).

The target: a geometric mean of at least 200× over the task race below,
against an agent on virtuoso-bridge-lite with the same model, and the right
answer. These three land between 9× and 500,000×; only the race decides.

## The proof: a task race (build it first)

A new `benchmark/tasks/`, on SKY130 and the stand-in Virtuoso, each task with
a checker for the right answer:

1. Review: find the mismatched pair and the badly built mirror in
   `demo_lib/ota_5t`.
2. Edit: resize a differential pair so both halves change or neither does.
3. Size: meet the 5T OTA spec at least power.
4. Yield: a 5-sigma failure rate at 5 corners.
5. VNC only: task 1 with SSH closed. (Raced where the network is still
   open; with nothing but the VNC desktop Bifrost types into the CIW, which
   needs a CIW on the rig.)

Two modes. **Scripted:** replay the tool calls a careful agent makes, through
each tool, to time the bridge itself; cheap, repeatable, fit for CI.
**Live:** the same model and prompt drive each tool; record wall time, model
turns, tokens, round trips, simulations and whether the answer is right. A
wrong answer scores nothing. The live mode needs a model API key; the report
names the model. The competitors are set up as `benchmark/competitors/bench.py`
sets them up.

## Where a new contributor starts

These are software projects. They need no circuit design, no Cadence licence
and no NDA material: everything runs against the stand-in Virtuoso
(`benchmark/competitors/standin.py`) and SKY130 with ngspice. Read
`CONTRIBUTING.md` first; `./scripts/preflight.sh` must pass before a push.

1. **The task race, scripted mode** (`benchmark/tasks/race.py`). Built
   2026-12-06: tasks 1 and 2 and a check of fifty independent calls, through
   Bifrost and both competitors, one call at a time and merged by hand, and
   Bifrost pipelined; and task 5 where SSH is closed but the network open
   (Bifrost's TCP relay against virtuoso-bridge-lite's daemon on the
   network; skillbridge cannot connect). Round trips and wall time are in
   `benchmark/REPORT.md` section 6. Task 3 raced 2026-12-09
   (`benchmark/tasks/design_race.py`, section 10): the SKY130 5T OTA sized
   through Bifrost as a mission and by hand and through both competitors,
   each round's script, OCEAN start, log and table through each tool's own
   means, OCEAN played with ngspice behind the stand-in. All 40 runs right;
   over a 20 ms round trip skillbridge was fastest (12.0 s, each step one
   SKILL call to a procedure the agent would have to write), Bifrost 15.8 s
   by hand and 17.4 s as a mission, virtuoso-bridge-lite 22.6 s; tool calls
   2 as a mission against 58 by hand and 76 through either competitor. It
   found and fixed a mission's round timing and a five-round-trip SFTP
   read. Task 4 raced the same day (`benchmark/tasks/yield_race.py`,
   section 11): the 5T OTA's offset, a failure rate of about 3e-7 at the
   worst of five corners, estimated by importance sampling through Bifrost
   as a high-sigma mission and by hand and through both competitors (each
   given the mission's estimator), against a reference computed apart by
   line sampling. All 40 runs right, every estimate within 8.5 %; over a
   20 ms round trip skillbridge 11.4 s, Bifrost 14.7 s as a mission (its
   rounds waited 0.3 s each to be read) and 24.6 s by hand,
   virtuoso-bridge-lite 17.0 s; tool calls 2 against 182 and 52. It found
   and fixed the mission's look time when rounds change size (158 s against
   about 10 s). Left: task 5 with nothing but the VNC desktop (Bifrost
   typing into the CIW: the rig needs a CIW), and the live mode.
2. **Pipelining in the relay client** (`server/src/bifrost_mcp/relay.py`).
   `SkillRelay.call_many` is built (2026-12-06): it sends independent calls
   together and matches each answer to its call by token. In the race,
   fifty calls over a 20 ms round trip took 38.2 ms, against 1,162 ms one at
   a time (stand-in; the mark was under 60 ms). Over the TCP relay a batch
   goes in one exchange (`skill_many`, 2026-12-06): fifty calls over 20 ms
   took 32.7 ms in a check, against 1,114 ms before. Agents send a batch
   with the `skill_batch` tool (`Ciw.run_many`, 2026-12-07, on the owner's
   word), and the race's pipelined way now goes through it.
3. **The mirror** (`server/src/bifrost_mcp/mirror.py`, `docs/mirror.md`).
   Built 2026-12-07 on the owner's word ("start the schematic cache"): each
   cell read whole is kept by library, cell and view with the version
   Virtuoso gave it, and agent.il keeps the same lines (`ag_schSync`). A
   second read inside `mirror.trust_s` (10 s) costs no round trip; after
   that, or after any tool that could change a design (our own writes
   included), one call checks, and a change made in Virtuoso shows there
   (tested against the unit tests' fake Virtuoso). The check compares the
   text, so Virtuoso still reads the cell (see 2026-12-08 below for the
   change stamp). Measured on the stand-in (`benchmark/tasks/mirror.py`,
   REPORT section 7, last run 2026-12-08): a scripted 30-turn review, 90
   reads of a 20 kB cell, took 659 ms with the mirror against 2,095 ms
   without it over a 20 ms round trip (30 calls instead of 90), and
   1,947 ms with every read checked, so the time saved depends on how
   many reads fall inside the trust window. 2026-12-08, on the owner's
   word: `get_instance` is mirrored too (`ag_instSync`), and a check can be
   answered by a change stamp without reading the cell (agent.il 1.4.0):
   the view's file sizes and times with the cellview's unsaved-changes flag,
   used only on a release where `skill_selftest`'s stamp check passed. On
   the stand-in, Virtuoso read the cell 16 times in that review with the
   stamp, against 30 without it and 90 with the mirror off. Left: a run on
   a real Virtuoso (checklist 7u).
4. **One-trip transactions** (`server/src/bifrost_mcp/transaction.py`,
   `docs/transactions.md`). Built 2026-12-08 on the owner's word ("start
   working on the new features that needs to be completed"): `tx_commit`
   sends its whole plan as one SKILL call (`ag_txCommit`, agent.il 1.5.0),
   which refuses it, writing nothing, if a value changed since `tx_begin` or
   the cell has unsaved edits, and otherwise sets every value, reads every
   one back once all callbacks have run and saves once, or puts every value
   back. Before, a commit took two calls per change and a save. Virtuoso and
   the laptop judge a value read back by one rule (`ag_sameValue`,
   `verify.compare`). `skill_selftest` checks it per release; where it
   fails, commits go a change at a time. Measured on the stand-in the same
   day (REPORT section 8): 50 changes over 20 ms in 27.7 ms in one call,
   2,325 ms a change at a time. Left: a run on a real Virtuoso (checklist 7v).
5. **Missions**. Built 2026-12-09 for sizing: `mission_start(spec, knobs,
   budget)` runs the `bo_*` or `optimise_*` rounds in the background, the
   corners at the end if asked; `mission_status` waits and reports; a human
   approves at checkpoints (`docs/missions.md`). Measured on SKY130 the same
   day (REPORT section 9): the same points as by hand, 11.1 s against 9.7 s,
   2 tool calls against 62. Left: `high_sigma_*` and `farm_*` under a
   mission, and a run on a real Virtuoso.

## Rules that do not bend

- NDA: no foundry, process node or device names, and no minimum length that
  implies a node. Neutral examples only (`demo_lib`, `ota_5t`,
  `agent_scratch`, `pdk_lib/nmos`); SKY130 is fine.
- A number is published only once measured, with what it was measured
  against. The SKILL layer has never run against a real Virtuoso; until it
  has, every SKILL number says "stand-in".
- A failed run is never a pass, and a competitor's number is never invented.

## Open questions

- The mirror's change stamp (2026-12-08): no SKILL call that gives a
  change counter was found in the documentation we could read, so the
  stamp is the view's file sizes and times with `modifiedButNotSaved`,
  which that documentation does not list either. `skill_selftest` checks
  it on each release before it is used; whether a true counter exists, and
  whether the flag behaves as assumed on every release, is still to be
  seen on a real Virtuoso (checklist 7u).
- One-trip transactions (2026-12-08) compare a staged value's "before"
  with the text Virtuoso's CDF gives for it, and assume that is the text
  `ag_getSch` prints; and they rely on `modifiedButNotSaved` to refuse a
  cell with unsaved edits. Both are checked by `skill_selftest` on each
  release, and are still to be seen on a real Virtuoso (checklist 7v).
- Over VNC a call costs about a second (typing). Batching there means one
  typed call carrying many expressions: built 2026-12-09 (`ag_rqMany`,
  agent.il 1.6.0; BACKLOG 41). What it saves over a real VNC link is still
  to be measured (race task 5, VNC only).
- Model turn times and token counts depend on the model; the race fixes the
  model and reports it.
