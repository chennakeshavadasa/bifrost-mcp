# Backlog

Every request made in conversation, with its honest status. This file exists
because things were asked for once, agreed to, and then not done — and that
is not visible from a commit log, which only records what *was* built.

Nothing is removed from this file. Items that will not be built are marked
`WON'T` with the reason, so a decision is never silently re-made as a
forgetting.

Status: **DONE** · **OPEN** — agreed, not started · **PART** — partly built ·
**BLOCKED** — needs the owner · **WON'T** — decided against, with a reason.

---

## Blocked on the owner

| # | What | Status | Note |
|---|---|---|---|
| 1 | ~~Make the repository public~~ | **DONE** | Public by 2026-12-05. The history was replaced with a single fresh commit the same day, at the owner's request, because earlier commits named the foundry, a process node and device models. |
| 1b | ~~Rename the repository to `bifrost-mcp`~~ | **DONE** | Done by the owner, 2026-12-05. github.com/chennakeshavadasa/bifrost-mcp |
| 2 | Validate against a real Virtuoso | **BLOCKED** | Needs the owner at the VNC desktop. 78 SKILL procedures and all generated OCEAN have never executed against a real CIW. `docs/manual-test-checklist.md` is the script. **Still the single most important open item.** |

## Agreed and not yet built

These were asked for explicitly, agreed to, and are outstanding. They are
the reason this file exists.

| # | What | Status | Asked |
|---|---|---|---|
| 3 | ~~Regression CI for analog~~ | **DONE** | `regression.py`, `save_baseline` / `check_regression`, the `analog-regression` skill, and (2026-12-05) the unattended run: `run_regressions` re-runs every baseline that names its script and table and reports only regressions; `bifrost regress` runs it from cron or Task Scheduler on the designer's machine, silent with exit 0 when nothing regressed. Not yet run against a real Virtuoso. |
| 4 | ~~Node migration via the designer's own porting scripts~~ | **DONE** | `migrate.py`, `register_migration_hook` / `migrate_cell`, and the `node-migration` skill |
| 5 | ~~Multi-server parallel runs, corners across a farm instead of serially on one box~~ | **DONE** | `farm.py`, `farm_hosts` / `farm_add_host` / `farm_remove_host` / `farm_plan` / `farm_run` / `farm_status` / `farm_collect`, `/bf-corners`. Sized by free licences less `farm.leave_free`; every row names its host. Monte Carlo split by iteration block (`farm_monte_carlo`, 2026-12-05): each shard runs its own `?startIter` block of one sequence, and `farm_collect` refuses to quote a yield if shards repeated each other's samples. Not yet run on a real farm. |
| 6 | ~~SOS version-control wrappers~~ | **DONE** | `sos.py`, `sos_status` / `sos_checkout` / `sos_checkin` |
| 7 | **More transports** | **DONE** | Five now: shared filesystem (`sharedfs.py`) and, on the owner's word of 2026-12-06 ("7th really need it"), the TCP relay (`tcprelay.py`, `skill/ag_tcp.py`, `tcp_relay`). It is the one channel that listens on a port, so it is off by default and started only on request: TLS with a pinned certificate, a 128-bit token made on the server and read back over the pixel channel, one client, three failed logins or an idle timeout end it. SKILL rides it through the relay's pipes where SSH is closed. `docs/tcp-relay.md`. Not yet run against a real site's firewall. |

| 31 | ~~From running simulations to learning the circuit: a surrogate per block, surrogate-guided sizing, high-sigma yield, symbolic small-signal~~ | **DONE** | Built 2026-12-05: `surrogate.py` (a Gaussian process per metric, graded on held-out runs; every runs table read is training data, kept in the journal), `bayesopt.py` (constrained Bayesian optimisation on the optimiser's fences, ending in a simulated proposal), `highsigma.py` (importance sampling around the most probable failure points, an estimate with a 95 % interval and its assumptions); nine tools, `/bf-high-sigma`. Measured against the pattern search (on formulas with a known optimum, and on SKY130 circuits in ngspice) and against exact failure rates (`benchmark/REPORT.md`). In the website guide (sections 10 and 15). Symbolic small-signal analysis built 2026-12-06 at the owner's request: `smallsignal.py` and the `small_signal` tool solve a schematic's small-signal model (gm, gmb, gds, Cgs, Cgd, Cdb, Csb; matched devices share symbols) for Vout/Vin with sympy, and with the operating point give every pole and zero exactly and the shortest formula within 10 % of each; checked against textbook results and an independent numeric solve (`tests/test_smallsignal.py`). Not yet run against a real Virtuoso. |
| 32 | ~~A quantitative benchmark: channels, design tasks spec to verified design, against virtuoso-bridge-lite and skillbridge~~ | **DONE** | `benchmark/`, measured 2026-12-05 and generated into `benchmark/REPORT.md`, its CSV and charts, and the website page (nithinpuru.com/bifrost/benchmark) by `benchmark/summarise.py`: both optimisers on two SKY130 circuits (5T and two-stage OTA) in ngspice, every final design re-simulated (at the owner's request, a real open PDK, not made-up models); sizing on formulas with a known optimum; high-sigma coverage against exact rates; the channels before and after Channel v2 on the live rig, like for like (kept in REPORT.md, off the site: the owner, 2026-12-05, the pixel channel is too slow to be worth comparing); and Bifrost against virtuoso-bridge-lite over SSH on commands and files, each through its own code, at loopback and a 20 ms round trip, no errors (`benchmark/competitors/`; the run shared two cores with the SSH server, stated in the report). SKILL calls are not compared (owner, 2026-12-05: Bifrost does not send SKILL over SSH yet; item 35). The LDO and comparator tasks were dropped (owner, 2026-12-05: the two OTAs are enough). It found that calibration switched to 8-bit cells whenever it could prove them, though 4 bits read faster on the rig; fixed 2026-12-06: the cause was a palette reset after every 8-bit read (about 0.7 s each) and a render alias that was never used; calibration now times a full frame at each depth and keeps 8 bits only if it moves data at least 1.25 times as fast. |
| 33 | ~~Channel v2: a much faster pixel channel~~ | **DONE** | 2026-12-05: streaming (one typed command per read, a key per frame), vectorised decoding, 8-bit cells proven at calibration (`cal8`, `MIN_SEPARATION_8`), gzip with frame version 2. On the rig, 300 kB of PSF-style text 117.2 s to 5.7 s (2,561 to 52,493 B/s), exact. `docs/protocol.md`; `scripts/channel_bench.py` measures it (`--repo` for a baseline). Not yet measured over a VPN or on a real EDA desktop. |
| 34 | ~~A self-validating, release-adaptive SKILL layer~~ | **DONE** | 2026-12-05: `selftest.py` reads agent.il into a dependency map (52 procedures, 63 functions, 615 call sites, string-named callbacks, fboundp-guarded calls optional); three checks (defined, documented argument counts from the release's SKILL Finder, 15 opt-in behaviour checks on two cells in scratch); a record per release in the config; a gate in `Ciw.run` that refuses a call that cannot work there, with what to do instead; `copy_cell` rebuilds from a manifest where the release cannot copy. `skill_selftest`, `skill_compat`, `/bf-selftest`, `bifrost selftest`; `docs/selftest.md`. Not yet run against a real Virtuoso (checklist 7r). Not done: alternative SKILL for a refused procedure other than copy_cell; those are refused with a manual workaround. |
| 35 | ~~SKILL calls over SSH, to compete with virtuoso-bridge-lite and skillbridge where a site allows SSH~~ | **DONE** | Asked for 2026-12-06 ("35 do it") and built the same day with no listening port: `skill_relay`, `relay.py`, `ag_relay.sh`, `ag_relayStart` and its handlers in agent.il (docs/relay.md). Virtuoso starts the helper as its own child; one SSH channel carries each checksummed ag_rq call through two named pipes only this account can open; every line of the answer comes back at once; a call that cannot go through is typed. Tested with a stand-in for Virtuoso (tests/test_relay.py). **Timed against the other two tools 2026-12-06**, against a stand-in Virtuoso, not a real one, over a 20 ms round trip, at 9b9540c after the fixes below (88 rows, no errors; benchmark/REPORT.md section 5): open and first call 253 ms (skillbridge 296, virtuoso-bridge-lite 1,675); a short call 21.6 ms (skillbridge 21.0, virtuoso-bridge-lite 85.4); a 100 kB answer 24.5 ms, no clear winner (skillbridge 42.8, its calls in two groups near 22 and 65 ms, the quick ones faster than Bifrost; virtuoso-bridge-lite 64.8); a 1 MB answer 35.4 ms (skillbridge 50.4, virtuoso-bridge-lite 292). Over the TCP relay a short call took 21.4 ms. Big answers were slow at first (427 ms for 1 MB in the run at 7d067ae): `ag_relay.sh serve` copied the answer with the shell's `read`, a byte per system call. Fixed the same day: answers over 32 lines go through `head -n` in blocks, the client's line readers are linear, and the stand-in's quadratic line cutting is fixed. Short calls took 23.9 ms at first (at 4aae6d9): the bridge started a `cat` per call and the journal synced two records to disk per call; both removed (eba616c, 9b9540c; the journal now syncs in the background), 21.6 ms after. skillbridge still wins short calls by 0.6 ms: paramiko is Python where it rides OpenSSH, and Bifrost, listening on nothing, has one more process per hop. Not yet: run against a real Virtuoso (checklist 7s). |
| 36 | The schematic mirror: reads answered on the laptop (ROADMAP layer 1) | **DONE** | Asked for 2026-12-07 ("start the schematic cache"); built the same day: `mirror.py`, `ag_schSync` and `ag_schLines` in agent.il 1.3.0, `tests/test_mirror.py`, `docs/mirror.md`. Measured on the stand-in (`benchmark/tasks/mirror.py`, REPORT section 7): a 90-read review of a 20 kB cell took 726 ms with it and 2,336 ms without over 20 ms, 0 of 13,500 reads wrong (re-run 2026-12-08 under row 37: 659 ms and 2,095 ms); on the site's guide and benchmark page. Never run against a real Virtuoso (checklist 7u). |
| 37 | Mirror `get_instance`, and a cheaper check: a change stamp instead of re-reading the cell (ROADMAP layer 1, open question) | **DONE** (stamp off until the self-test confirms it) | Asked for 2026-12-08 ("get it done"); built the same day: `ag_instSync`, `ag_viewStamp`, `ag_mirrorCheck`, `ag_markSaved`, `ag_stampInfo`, `ag_stampSelfTest` in agent.il 1.4.0; `Mirror.read_instance`; settings `mirror.stamp_s`, `mirror.stamp_needs_selftest`; the self-test's mirror and stamp checks; `tests/test_stamp_rules.py` (5,000 random histories, each rule needed, one known same-second limit). No change counter was found in the documentation we could read; `modifiedButNotSaved` and `stringToTime` are unconfirmed, so the stamp is used only where `skill_selftest` passed its stamp check. Timed on the stand-in (REPORT section 7, the stand-in counting its own reads): in the 90-read review Virtuoso read the cell 16 times with the stamp, 30 without it, 90 with the mirror off; one instance's review took 661 ms with the mirror and 2,056 ms without over 20 ms; 0 of 29,700 reads wrong. Needs a real Virtuoso (checklist 7u). `docs/mirror.md`. |
| 38 | One-trip transactions: an edit plan checked, then committed as one SKILL call that writes, reads back and rolls back on any mismatch (ROADMAP layer 2) | **DONE** (measured on the stand-in; never run on a real Virtuoso) | Started 2026-12-08 on the owner's word ("start working on the new features that needs to be completed"); built the same day: `ag_txCommit`, `ag_txPlan`, `ag_txAssign`, `ag_txRead`, `ag_txUndo`, `ag_sameValue`, `ag_siNumber` in agent.il 1.5.0 (78 SKILL procedures); `tx_commit` in one call with refusals (MISSING, BAD, STALE, UNSAVED), one save, every value read back after all callbacks, rollback; `tx_begin` through the mirror; the matched-pair check (`allow_unmatched`); safe retry; `tx_revert` in one call; fallback to a call per change; setting `transactions.one_trip`; the self-test's `transaction` check (18 checks); `docs/transactions.md`; checklist 7v. Also fixed: the mirror trusted its copy after a write inside one tool (`Ciw.on_call`). Measured the same day on the stand-in (`benchmark/tasks/transactions.py`, REPORT section 8): 50 changes over a 20 ms round trip in 27.7 ms in one call (1 round trip, 1 save), 2,325 ms a change at a time (101 round trips, 51 saves); 4 and 200 changes and loopback in the report. Also: reading a large cell's structure 26 ms to about 2 ms (`topology.py`). Left: a run on a real Virtuoso (checklist 7v). |
| 39 | Missions: the agent gives the spec, the knobs and a budget once, and the server runs the rounds (ROADMAP layer 3) | **DONE** for sizing (never run on a real Virtuoso) | Started 2026-12-09 on the owner's word ("go forward with building the next features", then "do all"): `mission.py` (budget, checkpoints, the loop, corners at the end; 27 tests on a fake runner) and four tools, `mission_start`, `mission_status` (async; waits up to 600 s for a checkpoint or the end), `mission_continue`, `mission_stop`, with an OCEAN runner that puts each round's script on the box, starts it with `ag_runOcean`, follows its log and reads its table. A session lock now keeps a mission's channel steps out of every tool; `stop` and `mission_stop` do not wait for it. With the same seed, a mission's proposal is the one `bo_start` stepped by hand gives (`tests/test_mission_tools.py`, 16 tests on a fake box). `docs/missions.md`. Left: high-sigma missions, rounds on the farm, a measurement on SKY130, a run on a real Virtuoso. |
| 29 | Name the project | **DONE** | **Bifrost**, chosen 2026-12-05. Renamed throughout: package `bifrost_mcp`, distribution `bifrost-mcp`, CLI `bifrost`, plugin `bifrost`, commands `/bf-*`, config `~/.bifrost`. Only the GitHub repo name is outstanding — see 1b. |

## Done

| # | What | Where |
|---|---|---|
| 8 | MCP server + Claude Code plugin driving Virtuoso over VNC only | the whole repo |
| 9 | Byte-exact reads: bytes painted as coloured cells, CRC-verified | `colorchan.py`, `pixel.py` |
| 10 | Rigorous testing | 1067 unit + 30 integration |
| 11 | Compare against Zhang's virtuoso-bridge-lite, take what is worth taking | README comparison table |
| 12 | Circuit recognition, design review, transactional edits, verification ledger, audit | `topology.py`, `review.py`, `transaction.py`, `tiers.py`, `audit.py` |
| 13 | Topology options (H3), testbench tiers (H2), PVT and Monte Carlo | `options.py`, `testbench.py`, `corners.py` |
| 14 | gm/ID characterisation and sizing on the designer's own models | `gmid.py` |
| 15 | Calibre DRC and LVS | `physver.py` |
| 16 | Maestro read and run | `maestro.py` |
| 17 | Fenced optimiser, ending in a proposal | `optimiser.py` |
| 18 | Plugin: 5 skills, 14 commands, with drift guards | `plugin/`, `tests/test_plugin.py` |
| 19 | **PDK as a black box** — attached by path, contents never read | `pdk.py`, `tests/test_pdk.py` |
| 20 | **Dialog and window robustness** — found from X, never answered blindly | `dialogs.py` |
| 21 | **Licence state and queue awareness** — a queued run is not a hung run | `licenses.py` |
| 22 | **SSH, SFTP and SCP transport** | `sshlink.py` |
| 23 | **Clipboard transport** (RFB server cut text, read-only) | `clipboard.py` |
| 24 | Architecture figure in the deck's style | `docs/make_architecture.py` |
| 30 | Documentation website at nithinpuru.com/bifrost: overview, guide and tool reference, asked for 2026-12-05 | `docs/make_web.py` writes the reference page; the site lives in the owner's portfolio repo |

## Decided against, with reasons

| # | What | Why |
|---|---|---|
| 25 | ~~SKILL API discovery (`skill-find`, `doc-search`)~~ | **DONE** | Built 2026-12-05 at the owner's request (earlier deferred to the full design flow): `skill_doc_info`, `skill_find` (with a live `fboundp` check), `skill_doc`, `skill_doc_search` in `skilldocs.py`. They search the installed SKILL Finder and reference pages on the server with read-only grep, find and sed, so nothing is downloaded over the pixel channel. Not yet run against a real installation. |
| 26 | ~~Schematic creation from a manifest~~ | **DONE** | Built 2026-12-05 at the owner's request: `build_schematic` (instances, parameters, nets by name, pins, optional symbol, exact coordinates where given; checked before sending, built as data by `ag_makeCell`, read back and compared) and `manifest_from_schematic` to copy, change and rebuild. Scratch library only, never overwrites. Not yet run against a real Virtuoso. |
| 27 | PVS / Pegasus DRC and LVS | Only Calibre's formats are written. A second physical-verification backend that has never run, for a tool the designer may not use, before the first has seen hardware. Build it if the designer says they use PVS. |
| 28 | `export-visio` | Nothing needs it. |

---

## How this file is kept

Add a row when something is asked for, in the same message it is asked in.
Move it to Done with the file that implements it. Never delete a row: an item
that was dropped should say so and say why, because the failure this file
exists to prevent is an agreement quietly expiring.
