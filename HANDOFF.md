# Handoff

Paste into a new session. Written to be read cold.

Repo: **https://github.com/chennakeshavadasa/bifrost-mcp**, public. Its history starts at one fresh commit (2026-12-05): earlier history named things the NDA covers and was not published.

```bash
git clone https://github.com/chennakeshavadasa/bifrost-mcp && cd bifrost-mcp
pip install -e "./server[dev,ocr]"     # add ,ssh for the SSH transport
./scripts/preflight.sh                 # runs exactly what CI runs
```

**Read `BACKLOG.md` first.** It lists every request the owner has made with
its status, including what was agreed and not built. It exists because
agreements expired quietly and the owner had to point it out. Add a row when
something is asked for; never delete one.

## What this is

**Bifrost** — an MCP server plus Claude Code plugin that drives Cadence
Virtuoso. The floor case is a VNC desktop and nothing else: no SSH, no file
transfer, clipboard off, nothing installable on the EDA box. Bytes come back
painted as **coloured terminal cells**, CRC-checked. Where a site allows
more, it finds and uses that instead.

150 tools · 1,300+ unit + 30 integration tests · 8 skills · 17 `/bf-*` commands. The plugin also ships as a Gemini CLI extension (`gemini/`); any MCP client and model works (`docs/any-agent.md`).

Read `docs/concepts.md` for why it is shaped this way, `docs/getting-started.md`
for a first session.

## Constraints that do not change

- **NDA.** The owner is an analog designer working under a foundry PDK
  non-disclosure agreement. Never name the foundry, the process node or its
  device models, and never commit PDK data, real netlists, device models or
  screenshots of real designs.
- **The PDK is attached by path, never opened.** `pdk.py` enforces it on
  every read on every channel. The simulation produces results; the kit
  produces nothing. Do not describe that boundary as cryptographic — it
  stops an agent wandering, not a person with a shell.
- **Do not drive the schematic GUI by clicking.** Type SKILL into the CIW.
- Writes go to a scratch library, no deletes, dry-run, rate limit, stop flag.

## The three items to build

### 1. Multi-server parallel runs (built 2026-12-05)
The owner: *"That is required for commercial."*

Built in `farm.py` with seven tools (`farm_hosts`, `farm_add_host`,
`farm_remove_host`, `farm_plan`, `farm_run`, `farm_status`, `farm_collect`)
and the `farm` config section. Each machine is its own `Stack`: a route that
runs commands (`primary`, `via_primary` = ssh run on the design server, or
`ssh` from here) and the shared simulation directory, proved both ways with a
nonce. A plan is sized by what lmstat says is free now, less
`farm.leave_free`, and refused with nothing to spare; `farm_run` re-reads the
licences and holds back shards that would queue. Every collated row names its
host and read channel; a planned corner with no result is never a pass.

Monte Carlo is split too (`farm_monte_carlo`, 2026-12-05), by iteration
block rather than by seed: shard k runs `?startIter first ?numIters n` of the
same sequence, rows carry global iteration numbers, and `farm_collect` checks
the merge (`farm.duplicated_samples`): if shards repeated each other's
samples, no yield is quoted. A release that numbers iterations locally leaves
rows missing, which reads as incomplete, never as samples.

### 2. Scheduling the overnight regression run (built 2026-12-05)
`save_baseline` can record the OCEAN script and results table behind a
baseline; `run_regressions(confirm=true)` re-runs every such baseline, waits
for AG_OCEAN_DONE, reads the table exactly, compares, and lists only what
regressed or could not be measured. `bifrost regress` runs it from a scheduler
on the designer's machine: no output and exit 0 when nothing regressed, the
report and exit 1 otherwise, exit 2 if the session could not start. It runs
there, not in a cloud scheduled task, because only that machine reaches the
design server. Not yet run against a real Virtuoso.

### 3. A fifth transport: the TCP relay (built 2026-12-06, on the owner's word)
First held back because it opens a **listening service on a corporate EDA
machine**, which is what a security scan finds. The owner asked for it anyway
("7th really need it"), so it is built as narrowly as it can be. It is off
until `tcp_relay("start", confirm=true)`. It uses TLS with the certificate
pinned by a fingerprint read back over the pixel channel, and a 128-bit token
made on the server and never typed. It takes one client; three failed logins,
an idle timeout or eight hours end it. See `docs/tcp-relay.md`. Say plainly to
anyone who asks that it is still an open port while it runs.

## Open, needing the owner

1. ~~Make the repo public.~~ Done by 2026-12-05 (BACKLOG item 1).
2. **Validate against real Virtuoso.** *Still the most important item.* None
   of the 80 SKILL procedures, none of the generated OCEAN, no DRC/LVS, no
   Maestro call has ever run against a real CIW. `docs/manual-test-checklist.md`
   is the script. Expect the first real session to be a debugging session.

## House rules, learned the hard way

- **SKILL is not Lisp here.** `agent.il` is C-like: no multi-line docstrings,
  no space in `let (`, `return()` only inside a `prog`. `skillcheck.py`
  enforces it.
- **The plugin's prose is tested.** `tests/test_plugin.py` checks every tool
  named in a skill or command against the live registry, fails if a tool
  nothing mentions ships, and caps a skill at 200 lines. Keep it.
- **Docs are generated.** `docs/make_reference.py` and
  `docs/make_architecture.py`; `tests/test_docs.py` fails if stale. The
  figure generator refuses overlaps, diagonals and stub arrows.
- **Python 3.13 dedents docstrings and earlier versions do not.** That made
  generated docs differ per interpreter and broke CI on three of four
  Pythons. Everything goes through `inspect.cleandoc`; keep it that way.
- **Test the wrapper, not just the parser.** Six attribute bugs shipped
  because `ShellResult` has `exit_code` and no `stderr`, and nothing executed
  the lines that read them. Good coverage of the wrong layer reads exactly
  like good coverage.
- Run `./scripts/preflight.sh` before pushing, and commit regenerated docs.

## Most recent work

Bifrost rename throughout; SOS wrappers; regression testing; node migration
via the designer's own porting hooks; shared-filesystem transport; the PDK
boundary; dialog robustness; licence queue awareness; full documentation set.
2026-12-05: the documentation website (nithinpuru.com/bifrost, exported by
`docs/make_web.py`); corners across several machines (`farm.py`); two SSH
fixes (`confirm` through `run_command`, and `~` paths over SSH and SFTP).
Also 2026-12-05: learning the circuit (`surrogate.py`, `bayesopt.py`,
`highsigma.py`, nine tools, `/bf-high-sigma`) and the benchmark
(`benchmark/REPORT.md`, generated with its charts and the website page by
`benchmark/summarise.py`): both optimisers on SKY130 circuits in ngspice
(`benchmark/design/sky130_compare.py`, PDK installed with ciel, path in
`SKY130_PDK`), the channels before and after Channel v2 on the live rig
(`benchmark/channels/bench.py --repo` for a baseline), high-sigma coverage.
BACKLOG items 31 and 32 say what is left. For Channel v2: calibration now chooses 4 or 8 bits per cell by timing both (see above).
2026-12-06: the SKILL relay (`relay.py`, `docs/relay.md`), symbolic small-signal analysis (`smallsignal.py`), and the TCP relay (`tcprelay.py`, `skill/ag_tcp.py`, `docs/tcp-relay.md`). A relay call that lost its answer is no longer typed again (`[relay_lost]`).
2026-12-07: `skill_batch` (`Ciw.run_many`), and the schematic mirror (BACKLOG 36, ROADMAP layer 1, on the owner's word "start the schematic cache"): `mirror.py`, `ag_schSync`/`ag_schLines` in agent.il 1.3.0, `tests/test_mirror.py`, `docs/mirror.md` (code c9f9f9c). Reads go through it from `get_schematic`, `analyse_circuit`, `review_schematic` and `Session.read_circuit`; `server.MIRROR_KEEPS` lists the tools that leave its copies trusted, and `guarded` distrusts them around every other tool. Measured the same day: `benchmark/tasks/mirror.py` (the stand-in answers `ag_getSch`, `ag_schSync` and a designer's edit on made-up cells `bench_N`) replays a 30-turn review, 3 reads a turn, an edit before turn 16, through `Mirror.read` (on, every read checked, off), virtuoso-bridge-lite and skillbridge; REPORT section 7, `results/mirror.json`, `figures/mirror.svg`. Over 20 ms: 726 ms on, 2,199 ms every read checked, 2,336 ms off, skillbridge 2,190 ms, virtuoso-bridge-lite 8,802 ms; 0 of 13,500 reads wrong. On the site (portfolio e912f6a, deploy succeeded): the guide's section 7 (figure `mirror.svg` from `scripts/gen-bifrost-figs.mjs`), a front-page card, the benchmark page's section 6, the reference (fresh), and the counts as they stood that day (settings 84; SKILL procedures 61; call sites 661; unit tests by `pytest --collect-only` without the integration tests 1,593). The smoke run failed only at `/hbc_transceiver/` at 360 px (363 px wide), the same failure as on origin/main before this push; every Bifrost page passed.
2026-12-08: `get_instance` mirrored and the change stamp (BACKLOG 37, on the owner's word "get it done"; code dd4318b): agent.il 1.4.0 (SKILL procedures 70 then) adds `ag_instSync`, `ag_mirrorCheck`, `ag_viewStamp`, `ag_viewFiles`, `ag_cvOpenNow`, `ag_markSaved`, `ag_stampInfo`, `ag_stampSelfTest`. A check answers `MIRROR same N stamp` without reading the cell when the view's file sizes and times match, there are no unsaved changes, what is open is known to equal the disk and the files are 5 s old; else it reads. The laptop asks for a read every `mirror.stamp_s` (60 s), on `fresh`, and always until `skill_selftest` has passed its stamp check on the release (`mirror.stamp_needs_selftest`; settings 86 then): `modifiedButNotSaved` and `stringToTime` are not in the documentation we could read. `tests/test_stamp_rules.py` is a model of the rules (5,000 random histories, no stale answer; the one known limit is a same-second write by another program right after Bifrost's save). `docs/mirror.md` says what it cannot see; checklist 7u has the real-Virtuoso steps; the self-test has 17 checks.
2026-12-08, measured: `benchmark/tasks/mirror.py` now runs the mirror with the stamp confirmed and not, every read checked (both ways), off, and `get_instance` (one instance with a made-up CDF of 60 parameters); the stand-in counts its own reads of the cell (`benchReads`), and its stamp is the cell's edit count (the best case). Over 20 ms: 659 ms with the mirror, 1,947 ms with every read checked, 2,095 ms off; Virtuoso read the cell 16 times in the review with the stamp, 30 without it, 90 with the mirror off; the instance's review 661 ms against 2,056 ms; 0 of 29,700 reads wrong (Bifrost commit f16d7b4; REPORT section 7, `docs/mirror.md`). The run was made at the local commit 6b9923a; the unpushed commits were then signed (made with `git commit-tree`, they had no signature), which renamed them and kept each tree, so the record names f16d7b4 with the tree hash and a note. On the site (portfolio e03055c, deploy succeeded): the guide's section 7 with these numbers, the mirror figure with the stamp's step, the self-test figure (17 checks), the benchmark page's section 6, the reference (fresh), and the counts (settings 86; SKILL procedures 70; unit tests by `pytest --collect-only` without the integration tests 1,618). The four site checks passed; the smoke run had 0 failures in 18 pages (the `/hbc_transceiver/` overflow at 360 px did not appear this time). The first full run failed for virtuoso-bridge-lite at 20 ms (678 and 630 errors): its daemon keeps each nonce 15 minutes and refuses requests once 4,096 are kept (`RB_NONCE_CACHE_MAX`, its default), and the two rounds of the compressed review sent it about 5,400. That run was not published; each round trip now runs on a fresh rig, with virtuoso-bridge-lite's settings untouched.

2026-12-08: one-trip transactions (BACKLOG 38, ROADMAP layer 2, on the owner's word "start working on the new features that needs to be completed"): agent.il 1.5.0 (SKILL procedures 78 then) adds `ag_txCommit`, `ag_txPlan`, `ag_txAssign`, `ag_txRead`, `ag_txRow`, `ag_txUndo`, `ag_sameValue`, `ag_siNumber`. `tx_commit` sends the plan as one call; Virtuoso refuses it, writing nothing, on MISSING, BAD, STALE or UNSAVED, else sets every value, reads every one back after all callbacks, saves once, or puts every value back (MIXED if one will not go back: not saved). `tx_begin` reads through the mirror; matched-pair check (`allow_unmatched`); safe retry after a lost answer; `tx_revert` in one call; a call per change on an older agent.il, a refused gate, `revert_on_failure=false`, a value a plan cannot carry, or `transactions.one_trip=false` (settings 87 then). The value rule is `verify.compare`'s: `tests/fake_ciw.py` ports the SKILL step by step and `tests/test_transaction.py` holds it to parse_si over 486 values and to compare over 36,481 pairs. Self-test: a `transaction` check, 18 checks. Fixed on the way: the mirror trusted its copy after a write made inside one tool (`skill_selftest`'s copy check would have read a stale cell over a fast link); `Ciw.on_call` now ends the trust for any call but a known read (`mirror.READS`). Measured the same day (next line).
2026-12-08, measured: `benchmark/tasks/transactions.py` times one transaction (begin, stages, commit, revert) on the stand-in's cell of 280 transistors: Bifrost in one call and a change at a time, and the same edits through virtuoso-bridge-lite and skillbridge, a call per edit and merged by hand into one call; 4, 50 and 200 changes; loopback and 20 ms; a fresh rig per size (virtuoso-bridge-lite's 4,096-request nonce budget sets the repeats: 10 runs of each way for 4 and 50 changes, 5 for 200). `standin.py` now emulates `ag_setParam`, `ag_checkAndSave`, `ag_txPlan` and `ag_txCommit` (refusals, a forced rollback with `failLast`) and counts its saves (`benchSaves`). Over 20 ms, 50 changes: 27.7 ms in one call (1 round trip, 1 save) against 2,325 ms a change at a time (101 round trips, 51 saves), 84 times; 0 of 300 runs wrong (Bifrost commit 5c8dd5f; REPORT section 8, `docs/transactions.md`). On the way: the one-call commit of 50 changes took about 31 ms on loopback, most of it reading the cell's structure on the laptop (`Circuit.from_netlist` checked every net against every device, `differential_pairs` every two transistors: about 26 ms and 10 ms); both now group first (about 2 ms and 0.1 ms, the same answers, a test over 300 random cells; commit 940bec5). On the site (portfolio 15eecdc, deploy succeeded): the guide's section 8 with the one-call commit, a new transaction figure and these numbers; the benchmark page's section 7; the landing page's transactions card and paragraph; the self-test figure (18 checks) and the architecture figure (78 procedures); the reference (fresh); the counts (SKILL procedures 78; unit tests 1,662 by the bench venv's `pytest --collect-only` without the integration tests, the count `make_web.py --check` holds the site to; the system Python has no sympy, skips the 15 small-signal tests and counts 1,647). The four site checks passed; the smoke run had 0 failures in 18 pages.
2026-12-09: missions (BACKLOG 39, ROADMAP layer 3, on the owner's word "go forward with building the next features", then "do all" over the backlog figure; real-Virtuoso testing is left for someone else later). `mission.py` turns the loop (code a1576db) and `server.py` runs it (d966022): `mission_start` takes `bo_start`'s arguments and fences (or `optimise_start`'s, `method="pattern"`) plus a budget (`{"sims", "minutes"}`, 8 to 400 and 1 to 1,440) and optional corners, and a thread runs each round through `_OceanRounds` (put the script with `put_remote`, `ag_runOcean`, read the log and the table with `read_remote`; files `<home>/sim/<cell>/m_<name>_<round>_<tag>.*`, a tag per launch). Checkpoints: `budget`, `failing` (two rounds with no usable number), `licence`; it ends in a proposal or a question (`spec_not_met`, `corners`, `no_numbers`), never a write. `mission_status` is the first async tool (`guarded` has an async branch; FastMCP's `Context` reports progress; `docs/make_reference.py` now reads `async def` and hides `ctx`). `SESSION.lock` (an RLock in `Session`) is held by every tool and by the mission thread per channel step; `UNLOCKED` = `stop`, `mission_stop`; `stop` stops every mission. tools then: 149; unit tests then: 1,705 in the bench venv. `docs/missions.md`. Not yet: high-sigma missions, rounds on the farm, a real Virtuoso.
2026-12-09, measured: `benchmark/tasks/missions.py` sizes the SKY130 5T OTA (ngspice, 4 cores) by Bayesian optimisation for five seeds, stepped by hand as `bo_start`/`bo_step` would and as a `mission.Mission` on its own thread, then runs the proposal at 15 corners; a checkpoint run asks for 70 dB with a budget of 24. The first run found the fixed first look (2 s after a round started) too late for ngspice rounds of 0.12 s: 47.8 s as a mission against 10.7 s by hand (medians), 37.4 s of it waiting. So `mission.py` now times its rounds (2db70b5): the first look at 0.9 of the expected time, gaps of a tenth of it growing 1.5 times, every wait at least four times the last look's cost and at most 60 s, and a round that waited for a licence is not used to time the runs. Run again (16eefa1): 11.1 s against 9.7 s, 0.81 s waiting, 1.3 looks a round; the same points in every seed; 62 tool calls by hand against 2; every proposal fails 7 or 8 of the 15 corners and the mission ends with its `corners` question. REPORT section 9 (`summarise.py`: `missions_section`, `figures/missions.svg`, `results/missions.csv`; the old schedule's run is `results/missions_before_poll.json`, made in a worktree at 7df16e0 with this harness). Unit tests 1,709 in the bench venv.
2026-12-09, raced (BACKLOG 40, ROADMAP project 1, task 3; the owner's "do all"): `benchmark/tasks/design_race.py` sizes the SKY130 5T OTA (Bayesian, budget 200 in rounds of 4, seeds 0 to 4) through Bifrost as a mission and by hand (the tools in-process, on the rig's SSH link and SKILL relay), virtuoso-bridge-lite (its SSH runner for files, `execute_skill` for the start) and skillbridge (`benchWrite`, `system()`, `benchFile`), on `bench.py`'s rig at loopback and 20 ms. The stand-in now writes and reads files for skillbridge, answers `ag_runOcean` and vbl's `load()` of a temp file, and passes each OCEAN start (a UDP datagram, port in `~/bench/ocean_port`) to the harness's `EdaSim`, which runs the script's runs in ngspice on cores 2 and 3 and writes the table and the log's end. The competitors get Bifrost's `render_script`, parser and optimiser; the by-hand lanes get a perfect wait. Checked after the clock: same points as every lane, scripts arrived as sent, reads match disk, each proposal re-simulated (sky130_compare's check). Building it found three Bifrost bugs (c4db9c7 sixteen result tools read over pixels whatever else was up; 24a6bf9 scripts typed over VNC with SSH up; 79c3b8e `mission_status` answered up to 1 s late), and its first full run (53eefd1, kept as `results/design_race_before_fixes.json`) two more: a mission counted its look's own time as the round's, so rounds over 20 ms were read a median 0.83 s late (833c269), and an SFTP read took five round trips, now three, with `TCP_NODELAY` on the SSH link (8b4b045; 108 to 65.5 ms a read over 20 ms). The harness's summary rounded power to 1e-4 W (88ceafb). Run at 8b4b045: 40 of 40 right; over 20 ms 17.4 s as a mission, 15.8 s by hand, 22.6 s virtuoso-bridge-lite, 12.0 s skillbridge; channel a round 266, 665 and 94 ms; tool calls 2, 58 (39), 76. REPORT section 10 (`design_race_section`, `figures/design_race.svg`, `results/design_race.csv`). Rerun (about 10 minutes): `export SKY130_PDK=<dir>/sky130A; taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/design_race.py --vbl <dir> --skillbridge <dir> --key <key>`, then `python3 benchmark/summarise.py`.
2026-12-09, high-sigma missions (BACKLOG 39, the backlog figure's "Missions: BO, high-sigma and farm runs in the background"; the owner's "do all"): `mission.py` drives two engine faces, `Sizing` (as before) and `Estimating` (one `highsigma.HighSigma` per condition: a corner's label, or "" for the bench as drawn), through `Mission` (643570f). Every round is one script holding each unfinished corner's batch; the budget is shared, split evenly between the corners still estimating, a sampling batch cut to its share (`HighSigma.batch` set for the call); each engine's own `max_sims` is set out of reach so only the mission's budget stops it. `HighSigma` gained `prefix` (run labels `<corner>_h<round>_...`), `reached`, and `drop()`: a corner none of whose runs in a round produced a number has the round dropped, not scored (an MPFP round's search is then not taken as settled). Outcomes: `estimate` (every corner reached its target) or `question` (`no_estimate`); checkpoints as sizing, `failing` naming the corner. `high_sigma_mission` (556b10e) takes `high_sigma_start`'s arguments and fences plus `corners` (`_mission_corners`, one estimate each, at most 20) and `budget` (default 3,000 a corner, least each corner's exploring runs plus 500, most 100,000); `_OceanRounds` builds each run at `Candidate.corner`'s Run. Building it found that a round read at its first look raised the time estimate: after a 5-run round read at the 0.05 s floor, each 250-run round was first looked at up to 2.7 s late; now a first-look time only lowers the estimate, and the next first look and gaps are at most 1.5 times it (`Mission.bound_s`, d092ab2). Tested on the plane of `tests/test_highsigma.py` (exact answers) in `tests/test_mission.py` and on the fake box in `tests/test_mission_tools.py`; with the same seed and no corners a mission estimates exactly what `high_sigma_start` stepped by hand does. Raced on SKY130 in task 4 (next entry). 150 tools.
2026-12-09, raced (BACKLOG 40, ROADMAP project 1, task 4; the owner's "do all"): `benchmark/yield/sky130_offset.py` is the bench and the reference. The 5T OTA task 3's mission proposed for seed 0, in the unity-gain bench; the metric is the offset V(out) - V(inp); the variation is four threshold shifts (gate-offset DC sources on M1 to M4, sigma A_VT/sqrt(2WL) with an assumed A_VT of 5 mV um: 0.455 mV on the pair, 1.27 mV on the load); spec |offset| <= 8 mV; corners tt, ss, ff, sf, fs at 27 C. ngspice runs many operating points in one process (`alter`, `op`, `print` with `numdgt=12`; reltol 1e-6, since the default 1e-3 left up to 12 uV of noise). The reference is line sampling with Gauss-Hermite quadrature through the HL-RF most probable failure point (roots by the secant method): ss worst, 2.96e-7 (4.99 sigma); it agreed to six figures on 27, 125 and 343 lines, and with 200,000 plain runs a corner at a 2 % limit (`results/yield_reference.json`, 214.5 s on 4 cores: `python3 benchmark/yield/sky130_offset.py 0,1,2,3`). `benchmark/tasks/yield_race.py` (`YieldSim` plays OCEAN: the corner from the script's `modelFile`, the shifts from the row's tags) runs four lanes for seeds 0 to 4 at loopback and 20 ms: Bifrost as a mission (`high_sigma_mission`, five corners, budget 100,000) and by hand (`high_sigma_start` per corner, seeded seed + i, corners in turn), virtuoso-bridge-lite and skillbridge (their own means, one script a round, `mission.make_estimating` as the agent's engine). Checks: the same points per corner in every lane, scripts and reads intact, every estimate within 20 % of the reference. Result (Bifrost 4e166b1): 40 of 40 right; every estimate within 8.5 % (median 4.0 %), 25 of 25 intervals holding the reference in every lane; over 20 ms 14.7 s as a mission, 24.6 s by hand, 17.0 s virtuoso-bridge-lite, 11.4 s skillbridge; 2 tool calls against 182 and 52. The mission's rounds waited 0.3 s each to be read (the look gap is at least four looks' time; the other lanes read each round the moment it ended): the 3.9 s of waiting is more than the 3.4 s the mission trails skillbridge by, so a look that waits on the box for the round to end may close most of that gap (an estimate; not built). The first run (one seed, loopback, 94593ec; `results/yield_race_before_fix.json`) found the mission taking 158 s against about 10 s: the look time scaled the last round's time to the next round's runs, though part of it is fixed, so each 1,250-run round waited up to 23.5 s; fixed in `Mission._expected` (4e166b1). REPORT section 11, `figures/yield_race.svg`, `figures/yield_race_estimates.svg`, `results/yield_race.csv`; rerun about 15 minutes on the competitor recipe: `taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/yield_race.py --vbl <dir> --skillbridge <dir> --key <key>` with `SKY130_PDK` set, then `python3 benchmark/summarise.py`.
2026-12-09, batching over VNC (BACKLOG 41, the backlog figure's "Batching over VNC"; the owner's "do all"): agent.il 1.6.0 adds `ag_rqMany(tok ck1 ck2 exprs)` and `ag_join`. The checksum is the Adler-32 of the expressions joined by "\n" (no expression holds one), so ERRCK means nothing ran; each expression is evaluated as `ag_rq` evaluates one, under token `tok.i`, with `ag_quiet` set so no page is written while they run; the one answer (status OK) has `<<CALL i/n st=S lines=k>>` before each call's lines. `ag_relayServe` accepts `ag_rqMany(` lines. In `ciw.py`: `run_batch` (vets, then `_batch`: over the relay if up, else typed and read with up to 20 pages), and `run_many`'s typed path batches through `_batch` when `_types_batches()` (the agent.il version learned from an exact read's header `v=` is 1.6.0 or later, `typing.batch`, and the gate does not list `ag_rqMany`, `ag_join` or LOAD broken); batches of up to 20 calls and `MAX_EXPR_CHARS + 40` typed characters; `ag_page`, `ag_rq`, `ag_rqMany` refused in any batch. A batch with no answer gives SkillTimeout, then `[batch_answer_lost]` for its other calls, then `[not_run]`. `_parse` now keeps a page's lines exactly (empty lines too) when their count matches the header's `lines=`; OCR reads still strip. `skill_selftest`'s **batch** check (needs agent.il 1.6.0, else no verdict): `1+2`, `car(1)`, `strcat("a" "b")` in one call must answer OK, ERR, OK; a batch one checksum off must be refused whole and leave `bfBatchProbe` nil. Tests: `tests/test_ciw.py` (11 new), `tests/test_relay.py`, `tests/test_selftest.py` (3 new); `fake_ciw.py` emulates `ag_rqMany`. Never run on a real Virtuoso, and not yet timed over a VNC link: that is race task 5 (VNC only, BACKLOG 40), which needs a CIW stand-in window in the Xvnc rig (`tests/integration/rig.sh`).

## Next, for whoever picks this up (2026-12-06)

1. ~~Website: draw the fifth channel.~~ Done 2026-12-06: the TCP relay is in
   both site figures and the repo's architecture figure, on an even grid
   (portfolio f03c3e7, bifrost-mcp 4e18729). The README now shows the site's
   architecture and design-flow figures, rendered to `docs/readme-*.png` (owner,
   2026-12-06; how, in docs/README.md).
2. ~~The competitor benchmark with Bifrost's relays in the SKILL race~~
   (BACKLOG 35). Done 2026-12-06: see below.
3. ~~The SKILL relay's big answers.~~ Done 2026-12-06 (owner: "fix the 1 MB
   relay speed and rerun the benchmark"). `ag_relay.sh serve` copied the
   answer with the shell's `read`, a byte per system call; it now copies an
   answer over 32 lines with `head -n` (header count plus the end marker),
   in blocks (9494738). The client's line readers are linear now (a deque,
   not a buffer re-copied per line), and the stand-in's line cutting was
   quadratic and is fixed (88fece9). A 1 MB answer over 20 ms: 427 ms
   before, 38.8 ms after; on one machine 538 ms to 16.1 ms.
   The fix added one unit test; the site's home page count was raised to
   match, on the owner's word (`src/pages/bifrost/index.astro`, portfolio
   2f4b532), and the benchmark page went out with it (2bc1dfd).
4. ~~Short SKILL calls.~~ Done 2026-12-06 (owner: "make skillbridge lose
   the short calls too"). Two real costs found and removed: `ag_relay.sh
   bridge` started a `cat` per call to copy the answer (about 1 ms), and the
   journal synced each of a call's two records to disk before returning
   (about 1 ms on an idle machine). Now both ends copy a short answer in the
   shell and write it at once (eba616c), and the journal syncs in a
   background thread (9b9540c; a crash of Bifrost loses nothing, a power cut
   in that moment can lose the last records). A short call over 20 ms: 23.9
   ms before, 21.6 after; skillbridge 21.0, so skillbridge still wins it,
   by 0.6 ms. What is left is design, not waste: paramiko is Python where
   skillbridge rides OpenSSH's C client, and Bifrost, listening on nothing,
   passes each call through one more process (the bridge). A Python version
   of the relay helper was built and timed, and not shipped: no faster on a
   short call (21.6 and 21.9 ms), 15 ms slower to open
   (`benchmark/experiments/README.md`). The ssh-binary path is already 21.3
   ms. The site's benchmark page went out with the rerun
   (portfolio 22e0168), and the home page's test count with it (6980035).

5. ~~The task race, scripted, and pipelining~~ (ROADMAP.md projects 1
   and 2). Done 2026-12-06 (owner: "start building the task race and
   pipelining"). `SkillRelay.call_many` (abe858c) sends independent calls
   together: the first line alone, then up to 32 kB more before reading;
   answers matched by token; `RelayDown` says which answers came back and
   whether the rest may have run. The race found two problems before they
   shipped: Nagle's algorithm held a batch's second write for about a round
   trip (`ChannelStream` now sets `TCP_NODELAY`; fifty calls over 20 ms,
   58.7 to 38.4 ms in the check), and the TCP relay's `FrameSkillStream`
   held one line, so a batch would have lost lines (`Stream.pipelines`; since
   3e57861 the TCP relay takes a batch in one exchange, `skill_many`).
   `benchmark/tasks/race.py` replays review (9 calls, 3 waves), resize (10
   calls, 3 waves) and fifty calls through all three tools, one at a time
   and merged by hand, Bifrost also pipelined, and the review again with SSH
   closed (task 5, item e below); `benchmark/results/tasks.json`, REPORT.md
   section 6, `figures/tasks_network.svg`. Latest run (code at 74a9a85, 52
   rows, 0 of 780 runs with an error), over 20 ms: fifty calls 1,162 ms one
   at a time, 38.2 ms pipelined (ROADMAP mark: under 60). Honestly: run the
   same way, skillbridge was 3 to 11 % ahead of Bifrost; each at its best
   the two finished every task within 7.17 ms of each other;
   virtuoso-bridge-lite took 4.0× to 4.1× as long. On the website since
   2026-12-06 (owner: "put the race on the website"): section 5 of the
   benchmark page, its full table folded under the reading (summarise.py
   5047ab0, portfolio 3dca959, Cloudflare deploy succeeded). The
   `skill_batch` tool and `Ciw.run_many` are built (item d); the race's
   pipelined way goes through `run_many` since, and a rerun records
   `pipelined_via`. Race task 3 done 2026-12-09 (see "Most recent work").
   Race task 4 done 2026-12-09 too. Left: task 5 with nothing but the VNC
   desktop, the live mode. Rerun: `taskset -c 0,1 /opt/bench/venv/bin/python
   benchmark/tasks/race.py --vbl <dir> --skillbridge <dir>` on the
   competitor recipe below (about 7 minutes), then `python3
   benchmark/summarise.py`.

   **Overnight, 2026-12-06 (owner asleep: "keep working and finish the
   tasks", "keep committing as things get done").** In order; each item is
   pushed when checked, and ticked here:
   a. Done: the ssh-binary path pipelines as well as paramiko (fifty calls
      over 20 ms: 34.3 and 34.7 ms); nothing to fix.
   b. Done (3e57861): `skill_many` in `ag_tcp.py`, announced in its hello;
      `FrameSkillStream` sends held lines as one exchange (an older helper
      gets one line at a time). Fifty calls over the TCP relay at 20 ms:
      1,114 ms before, 32.7 ms after. On the way the race showed TCP relay
      answers of 20 to 70 kB waiting about 40 ms each (Nagle's algorithm and
      the client's delayed acknowledgement); both ends now set `TCP_NODELAY`
      (d50fcd1): a 20 kB answer 44.4 ms to 2.3 ms on loopback. Site test
      count 1,561 (portfolio 3b48eb6).
   c. Done, measured, no change shipped. One call, against the stand-in
      (Bifrost paramiko / ssh binary / skillbridge, medians of 15): 400 B
      1.22 / 1.46 / 0.61 ms on loopback, 23.15 / 23.05 / 22.14 ms at 20 ms;
      3 kB 2.62 / 2.55 / 0.73 and 24.28 / 24.07 / 22.17; 20 kB 2.57 / 2.49 /
      0.92 and 24.50 / 23.93 / 22.22. So about 1 ms a call is the design (one
      more process, the bridge, and a pipe opened per line and per answer),
      and once an answer is more than a few lines another 1 to 1.4 ms is the
      shell copying it on both ends: its `read` takes a byte per system call
      (about 0.27 µs a byte, each end) up to 32 lines, and a `head` per
      answer above. A Python `serve` (it starts once, with Virtuoso, so it
      costs no time to open) would take the serve end's half of that; the
      full Python helper (`benchmark/experiments/`) both halves, at 15 ms more
      to open. Neither removes the extra process, so neither would put
      Bifrost ahead of skillbridge at these tasks, only nearer: the owner's
      call, as it means a second relay to keep. Then measured on whole tasks
      (`benchmark/experiments/race_python_helper.py`, code 13b9c09, results
      and tables in `benchmark/experiments/README.md`): over 20 ms the full
      Python helper took 0.35 to 6 ms off each task, and skillbridge was
      still ahead at every task run the same way, by 0.3 to 7.1 ms (0.03 to
      3.5 %), against 0.8 to 13 ms with the shell helper. Nearer, not ahead,
      as predicted. Still not shipped; the experiment's two faults (its
      process name, and removing a newer serve's pipes) are fixed in it.
      The shipped `skill/ag_relay.sh` removed the pipes the same
      unconditional way. Fixed on the owner's word ("fix the pipe cleanup",
      8e8b8a7): serve removes them only while `serve.pid` names it. The case
      it closes is two Virtuosos of one account: when the first exited, its
      serve took the second's pipes and the second's calls went back to
      typing (measured on the old helper first). Its watcher now ends with
      it too: a serve killed outright (`ag_relayStop`) left the watcher
      running until Virtuoso exited, which then sent TERM to the serve's old
      process number (still running 6.5 s after the kill, before the fix).
      Two tests in `tests/test_relay.py`, failing on the old helper; site
      test count 1,563 (portfolio 3dca959).
   d. Done 2026-12-07 on the owner's word ("build the skill_batch tool and
      Ciw.run_many"): `Ciw.run_many` vets every expression before any is
      sent, sends them over the relay with `call_many` (typed one at a time
      without it) and returns an item per call; `RelayDown.reached` says
      which calls of a failed batch may have reached Virtuoso, so a lost
      answer leaves `[relay_lost]` for those and `[not_run]` for the rest,
      and nothing is typed again. `skill_batch` is the tool (the 145th);
      the plugin's transports skill, the server instructions, docs/relay.md
      and the generated references say when to use it. The race on the
      website: done when asked (item 5). Site: the 145th tool, 1,572 unit tests,
      `skill_batch` in the reference (portfolio f881611, deploy succeeded).
      That push's smoke failed only at `/hbc_transceiver/` at 360 px: for
      its first seconds that page's own simulation status line ("waiting
      for the first symbols") is 3 px too wide. Untouched origin/main fails
      the same way, on and off, so it is a timing race in that page, not
      Bifrost's (like the d3 failure on `/analytics/?demo`).
   e. Done (code 74a9a85; results with the next commit): race task 5, the
      review with SSH closed and the network open. Bifrost through its TCP
      relay; virtuoso-bridge-lite straight to its daemon over the network:
      it has a network mode (`VB_DAEMON_LISTEN_ALL=1`, in its .env template
      and ramic_bridge.il), so the report's capability rows no longer say it
      needs SSH (site corrected too, portfolio bc369fe, all four checks
      passed); skillbridge cannot connect (`python_server.py` binds
      localhost). That client opens a TCP connection per call, so
      `delay.py --handshake`, only in front of its daemon, charges each
      connection its handshake (checked: 21.6 to 42.0 ms a connection at
      20 ms). Over 20 ms, one call at a time: Bifrost 213 ms,
      virtuoso-bridge-lite 410 ms (about 2.1 round trips a call); merged by
      hand 72.7 and 149 ms; Bifrost pipelined 76.4 ms; Bifrost's TCP relay
      within 2.41 ms of its SSH path. Its frames are signed (HMAC), not
      encrypted (no TLS in its source at 78a616f). Not timed: the VNC-only
      case (Bifrost types into the CIW; the rig has none) and either tool's
      setup with SSH closed.

## Done: the competitor comparison, with Bifrost's relays (2026-12-06)

Measured 2026-12-06 at bifrost-mcp 9b9540c, after the relay and short-call
fixes (88 rows, both conditions, no errors, no uncommitted changes in the
code that ran, in `benchmark/results/competitors.json`; the runs before the
fixes are kept for the before and after: `competitors_before_relay_fix.json`
at 7d067ae, `competitors_before_short_fix.json` at 4aae6d9) and written up as section 5
of `benchmark/REPORT.md` by `benchmark/summarise.py`, pictures first: who is
fastest at each task (commands and files: Bifrost against
virtuoso-bridge-lite; SKILL calls: all three), then bar panels per task for
each condition (one picture for commands and files, one for SKILL calls),
then the full table. Bifrost's rows: commands and files over paramiko, the
ssh binary and the TCP relay; SKILL through its relay over SSH (paramiko,
ssh binary) and over the TCP relay. The pictures compare default paths
(Bifrost: paramiko, its SKILL relay over it); the TCP relay is in the text
and the table. The SKILL numbers are against a stand-in Virtuoso
(`standin.py`, which for Bifrost also does agent.il's checksum check and
108-column lines), never a real one, and every picture says so. Bifrost's
verification is reported apart: upload read-back (transfer and check), the
TCP relay's hash in the reply (client half 0.07 ms), the ag_rq checksum
(0.01 ms on the client; the far side's check is the stand-in's, not timed).

Over 20 ms: Bifrost fastest at connecting (commands 1.6×, SKILL
1.2×), running a command (1.5×), a 1 MB download (1.7×) and a 1 MB SKILL
answer (1.4×: 35.4 ms, skillbridge 50.4, virtuoso-bridge-lite 292);
virtuoso-bridge-lite at the checked upload (2.6×); skillbridge at short
SKILL calls (1.0×: 21.0 ms against 21.6). A 100 kB SKILL answer has no
clear winner (owner, 2026-12-06): skillbridge's calls fell into two groups
in this run (5 of 10 near 22 ms, 5 near 65 ms; median 42.8), its quick
calls beat Bifrost's 24.5 ms, and in two later runs all of them were quick
(22.0 and 22.3 ms). summarise.py now calls a task "no clear winner" when a
split like this decides it (`_unclear`), in the text, the winners picture
and the speed picture. Bifrost beat virtuoso-bridge-lite at all four SKILL tasks. The
pictures are 700 px wide, the website's text column. The website's
benchmark page carries it as section 4; the pixel channel section stays in
REPORT.md only. Rerun with the recipe below, then
`python3 benchmark/summarise.py --web <portfolio>/src/pages/bifrost/benchmark.md`.

Rerun 2026-12-06 18:40 at 8da6d9a, after `TCP_NODELAY` in the TCP relay
(88 rows, no errors; a fresh container on which every tool ran 3 to 20 %
slower than at 09:00, so compare within a run). Opening the TCP relay with
a first SKILL call: 147.75 to 91.16 ms over 20 ms, 46.26 to 4.24 ms on one
machine (`competitors_before_nodelay.json` keeps the 9b9540c run for that
before and after, which the report now gives). Over 20 ms: Bifrost fastest
at opening SKILL (267 ms; skillbridge 324, virtuoso-bridge-lite 1,683);
skillbridge at a short call (22.0 against 22.6 ms) and now at 100 kB (23.1
against 26.3 ms: all its calls were quick this time); 1 MB no clear winner
(skillbridge's calls in two groups, 3 of 10 near 34 ms; its median 54.8
against Bifrost's 38.6). The site page was republished from it.

Fixed 2026-12-06, after the benchmark found 4-bit cells reading faster than
8-bit while calibration chose 8: every 8-bit read reset the 256-colour
palette when it ended, so the next one paid about 0.7 s to set it again, and
the one-word render alias was never used (a stray line reset its record).
Now an 8-bit read leaves the palette in place, the alias is used, and
calibration times a full frame at each depth (`PixelChannel._choose_depth`,
`colorchan.choose_bits`) and keeps 8 bits only if it moves data at least 1.25
times as fast. On the rig it does: REPORT.md section 4 has the new numbers.

### Findings to keep (measured)
- skillbridge's server takes one client at a time with a listen backlog of 0.
  Any probe connection through the tunnel breaks the next client, which is
  why the harness checks readiness from /proc/net/tcp and /proc/net/unix.
- skillbridge in TCP mode: every call after the first on a connection waited
  about 86 ms even with no SSH. Length and body go out as two small writes,
  and Nagle plus the delayed ACK hold the second one.
- virtuoso-bridge-lite's paramiko backend refuses "StrictHostKeyChecking
  yes", because OpenSSH 9.6 reports it as "true". The harness leaves that
  option at its default.
- Starting a background job over SSH: `cd dir && nohup job &` backgrounds the
  whole list in a subshell that keeps the session's output open, so the SSH
  command never returns. Use `cd dir; nohup job > log 2>&1 < /dev/null &`.
- The stand-in must answer at once for every tool: its copy of ag_wrap was
  quadratic and charged Bifrost's big answers about 0.1 s (fixed 88fece9).
- `uncommitted_changes` in the results looks only at what a run executes
  (server/src, skill, benchmark/competitors): do not edit those during a run.
- The container can restart between turns: sshd then has to be started
  again (the recipe's sshd line); /opt/bench and the eda account survive.
- `delay.py` holds its connection tasks and ignores a half-close on a socket
  already gone; short-lived TLS connections to the TCP relay used to print
  tracebacks (no timing was affected).

### Setup recipe (the container is not kept)
```
apt-get install -y openssh-server openssh-client
useradd -m eda
ssh-keygen -t ed25519 -N "" -f /root/.ssh/bench_key
install -d -m700 -o eda -g eda /home/eda/.ssh
install -m600 -o eda -g eda /root/.ssh/bench_key.pub /home/eda/.ssh/authorized_keys
ssh-keygen -A && mkdir -p /run/sshd
taskset -c 2,3 /usr/sbin/sshd -p 2222 -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no \
    -o PermitRootLogin=no -o AllowUsers=eda
mkdir -p /opt/bench && cd /opt/bench
git clone https://github.com/Arcadia-1/virtuoso-bridge-lite && git -C virtuoso-bridge-lite checkout 78a616f
git clone https://github.com/unihd-cag/skillbridge && git -C skillbridge checkout 48f625c
python3 -m venv venv && venv/bin/pip install -e ./skillbridge -e ./virtuoso-bridge-lite -e "<bifrost>/server[dev,ssh]"
```
Then, from the bifrost repo, on an otherwise idle machine (it is a timing
run, so nothing else should be using the CPU):
```
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/competitors/bench.py \
    --vbl /opt/bench/virtuoso-bridge-lite --skillbridge /opt/bench/skillbridge \
    --key /root/.ssh/bench_key
```
About 4 minutes on four cores (client on 0,1, sshd and the delay proxies on
2,3). The harness copies `ag_relay.sh` and `ag_tcp.py` to the account and
starts them itself (the account needs python3 and openssl). Add `--cold 2 --repeats 3 --repeats-big 2` for a smoke run.
`--server-cores` defaults to 2,3 and is ignored with a note when the machine
does not have them.
