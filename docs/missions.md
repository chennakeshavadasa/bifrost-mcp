# Missions: a sizing job the server runs by itself

Sizing a block by hand is a loop of tool calls. Each round of `bo_step` is
`run_ocean`, `check_sim_log` (polled until the log ends) and `bo_step`: two
calls at least and usually three, each a model turn in which the model reads
JSON it does not need, for four simulations. A run of 20 rounds is about 60
turns. A mission hands that loop to the server: the agent gives the spec, the
knobs and a budget once, the server runs the rounds on a thread of its own,
and the agent hears back at a checkpoint or at the end.

```
mission_start("ota_power", "ota_tb_ideal", analyses, measures,
    variables={"w_in": {"min": 1e-6, "max": 8e-6, "start": 2e-6}},
    spec={"dc_gain_db": {"min": 50}, "ugbw_hz": {"min": 50e6}},
    objective={"metric": "power_w", "goal": "min"},
    block="agent_scratch/ota", budget={"sims": 60, "minutes": 120},
    confirm=true)                              returns at once
mission_status("ota_power", wait_s=600)        one call: a checkpoint or the end
```

## What it runs

The same engines as by hand: `method="bayes"` (the default) is `bo_start`'s
Bayesian optimisation, `method="pattern"` is `optimise_start`'s pattern
search. Same arguments, same fences, same meaning of better. With the same
seed a mission proposes the same point as `bo_start` stepped by hand; the
calls are what change (`tests/test_mission_tools.py` checks it on a fake box).

```mermaid
sequenceDiagram
  participant A as Agent
  participant S as Server (tool calls)
  participant M as Mission thread
  participant B as The box (OCEAN)
  A->>S: mission_start(spec, knobs, budget)
  S->>M: start
  S-->>A: running
  A->>S: mission_status(name, wait_s=600)
  loop every round, until a checkpoint or the end
    M->>M: the engine picks the next points
    M->>B: put the script, ag_runOcean (session lock held)
    loop until the log ends (first look when the round should end)
      M->>B: read the log (session lock held)
    end
    M->>B: read the table (session lock held)
    M->>M: the engine takes the results; the event goes in the journal
  end
  S-->>A: a checkpoint's question, or the proposal
```

Each round's files are `<home>/sim/<bench cell>/m_<name>_<round>_<tag>` with
`.ocn`, `.log` and `.txt`; the tag is new at every launch, so a log an earlier
mission of the same name left behind, already ending in `AG_OCEAN_DONE`, is
never read as this round's. `mission_status` shows the last round's files, so
`check_sim_log` can be pointed at its log.

## When it looks at a round

Each look at a round reads its log over the channel, so a mission that looks
too often spends the channel, and one that looks too late leaves a finished
round waiting. The mission times its rounds: from the sizing rounds that did
not wait for a licence it learns how long a simulation takes, first looks at
a round when 0.9 of the time it expects has gone, then after a tenth of that
time, each gap 1.5 times the one before. Until it has timed a round, and for
the corner run, it first looks after 0.25 s. Every wait is at least four times
as long as the last look took, so looking takes at most a fifth of the
channel's time, and at most 60 s. (`mission.py`, the `POLL_*` constants;
`tests/test_mission.py` checks each rule.)

## Checkpoints: where it stops and asks

```mermaid
stateDiagram-v2
  [*] --> running: mission_start
  running --> checkpoint: budget spent, spec not met
  running --> checkpoint: two rounds with no usable number
  running --> checkpoint: licence wait too long
  checkpoint --> running: mission_continue
  checkpoint --> stopped: mission_stop
  running --> stopped: mission_stop or stop
  running --> done: a proposal, or a question
  running --> failed: no number at all, or a channel error
```

| Checkpoint | When | What the designer decides |
|---|---|---|
| `budget` | the simulations or the minutes are spent and the best point does not meet the spec | more budget (`mission_continue(name, more_sims=..., more_minutes=...)`), or stop and change the bounds or the spec |
| `failing` | two rounds in a row gave no usable number: their logs reported trouble, or no row had every number | read the last round's log with `check_sim_log`, then continue or stop |
| `licence` | a round waited longer than `licence_wait_minutes` (10 by default) for a simulator licence | keep waiting (`mission_continue`) or stop |

Time spent waiting at a checkpoint does not count against the budget. A
round is never cut short: the time budget is checked between rounds, and a
pattern-search round can take the simulation count past its budget by at
most one round.

## How it ends

- **A proposal.** The best simulated point meets the spec (and, with
  `corners`, meets it at every corner). Nothing has been written to the
  design. Show the designer the start and the best point; if they accept it,
  apply it in a transaction, run the confirming simulation,
  `check_operating_point`, then the corners and Monte Carlo again.
- **A question.** The search converged short of the spec (`spec_not_met`),
  or the best point fails at a corner (`corners`, with the worst corner): the
  bounds, the spec or the corner models need the designer.
- **Failed.** No simulation produced every number the spec needs
  (`no_numbers`, quoting what the last troubled log said), or a channel
  failed. Nothing was written.
- **Stopped.** By `mission_stop` or by `stop`. A round in flight finishes on
  the box and is not read; the best point so far stays in `mission_status`.

## Corners

With `corners` (the same `processes`, `temps`, `supply_tolerance` or
`supply_values` and `max_runs` as `pvt_script`), the best point is run once
at every corner when sizing ends, outside the simulation budget, and judged
as `summarise_corners` judges it. That checks a proposal, not the design: it
is not recorded in the verification ledger. Once the change is applied, the
ledger needs its own runs.

## Rules it keeps

- The fences of `bo_start`: refused unless the ledger has the block cleared
  through `block_alone`; every spec and objective metric must be measured; at
  most 6 variables, each with the designer's bounds.
- `confirm=true` to start and to go on when `safety.confirm_writes` is on;
  refused in dry run, where no simulation would run.
- A budget of 8 to 400 simulations and 1 to 1,440 minutes of running time.
- A log that reports trouble makes nothing in its round believable: that
  round is not read.
- Every event goes into the journal (`mission_event`), and every table read
  teaches the bench's surrogate, as `read_sim_table` does.
- **The session lock.** Every tool holds it while it runs, and the mission's
  thread takes it for each channel step (put a script and start it, read a
  log, read a table), so its typing never lands inside a tool's. `stop` and
  `mission_stop` do not wait for it: the stop reaches a mission in the middle
  of an upload, and `stop` stops every mission.
- Missions live in the server's memory. A restart of the server ends them; the
  journal keeps their events and what they learned, and an OCEAN run already
  started finishes on the box without being read.

## What was measured

On SKY130 with ngspice (`benchmark/tasks/missions.py`, section 9 of
`benchmark/REPORT.md`): the 5T OTA sized by Bayesian optimisation for five
seeds, stepped by hand and as a mission, then checked at 15 corners. Both ways
chose the same points in the same order in every seed, and so the same
proposal. With the first schedule, a first look 2 s after a round started, a
mission took a median 47.8 s against 10.7 s by hand, 37.4 s of it waiting to
be read, since a round of four simulations took about 0.12 s. With the timed
schedule above it took 11.1 s against 9.7 s, 0.81 s of it waiting. The
agent's tool calls fell from 62 to 2. Asked for a gain of at least 70 dB with
a budget of 24 simulations, the mission stopped at its budget checkpoint, went
on with 24 more when told to, stopped there again and was stopped.

![Sizing the 5T OTA with Bifrost, stepped by hand and as a mission](../benchmark/figures/missions.svg)

The harness calls ngspice itself, so a look costs nothing there; on Virtuoso
each look reads a log over a channel, and that was not timed. No model ran:
the tool calls are counted, not timed.

## What is not done yet

- Missions size with the Bayesian and pattern engines only. High-sigma
  missions, and rounds spread over the farm's machines, are next.
- `ag_runOcean`, which a mission uses to start each round, has run only
  against the benchmark's stand-in, never in a real Virtuoso.
