# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Development continues (the owner's decision of 2026-12-04, lifting a hold
placed earlier that day).

### Added

- **Several SKILL calls in one typed call.** Over VNC, calls that go
  together (`skill_batch`'s; a long transaction plan's parts, where they
  fit) are typed as one call to
  `ag_rqMany` (agent.il 1.6.0), up to 20 at a time: one checksum over them
  all, so a character lost anywhere refuses the whole batch and none of it
  runs; each call evaluated in turn under its own token, an error kept to
  its own call; and one answer with each call's lines after a `<<CALL i/n
  st=S lines=k>>` line, read once (`Ciw.run_batch`, `docs/protocol.md`). The
  client batches only once an exact read has said agent.il 1.6.0 is loaded
  (the first call of a session goes alone), with `typing.batch` on, and
  unless `skill_selftest`'s new **batch** check failed on the release. A
  batch that gets no answer ends in a timeout for its first call and
  `[batch_answer_lost]` for the rest, none typed again. The SKILL relay
  carries `ag_rqMany` lines too. Tested on the fake Virtuoso; neither run on
  a real Virtuoso nor yet timed over a VNC link.
- **High-sigma missions.** `high_sigma_mission` hands over a whole
  high-sigma estimate, with the arguments and fences of `high_sigma_start`
  plus a budget for the whole job and, if given, corners in
  `mission_start`'s form. Each corner gets its own estimate, all in the same
  rounds (one script, one log and one table a round), sharing the budget:
  what is left is split between the corners still estimating, and a
  sampling batch is cut to its share. A round in which none of a corner's
  runs produced a number is dropped, not scored (`HighSigma.drop`): scored,
  each run would count as a failure with its weight. It stops at the
  sizing missions' checkpoints and ends in an estimate (every corner's
  interval within target; the worst corner first) or a question; served by
  `mission_status`, `mission_continue` and `mission_stop`. With the same
  seed and no corners it estimates exactly what `high_sigma_start` stepped
  by hand does (`tests/test_mission_tools.py`); tested on formulas with
  exact answers, then raced on SKY130 with ngspice: a 5-sigma failure rate
  at 5 corners through Bifrost as a mission and by hand and through
  virtuoso-bridge-lite and skillbridge, against a reference computed by
  another method (`benchmark/tasks/yield_race.py`,
  `benchmark/yield/sky130_offset.py`, `benchmark/REPORT.md` section 11).
  `docs/missions.md`. 150 tools.
- **Missions (ROADMAP layer 3).** `mission_start` hands over a whole sizing
  job, with the arguments and fences of `bo_start` (or `optimise_start`, as
  `method="pattern"`) plus a budget of simulations and minutes, and, if
  given, the corners to run the best point at. It returns at once; a thread
  writes each round's script, starts it, follows its log and reads its table.
  It stops at a checkpoint to ask (the budget spent before the spec is met;
  two rounds in a row with no usable number; a licence wait past
  `licence_wait_minutes`) and ends in a proposal or a question; nothing is
  written to the design, and the corner run is not a verification tier.
  `mission_status(name, wait_s)` holds its reply up to 600 s until a
  checkpoint or the end; `mission_continue` goes on, with more budget if
  given; `mission_stop` ends it. Every tool now holds a session lock, which
  the mission's thread takes for each channel step; `stop` and
  `mission_stop` do not wait for it, and `stop` stops every mission.
  A mission times its rounds and first looks at one when it should end
  (a first look 2 s after the start left rounds of a tenth of a second
  waiting). Measured on SKY130 with ngspice (`benchmark/tasks/missions.py`,
  `benchmark/REPORT.md` section 9), and raced against stepping by hand and
  against virtuoso-bridge-lite and skillbridge through the stand-in over
  SSH (`benchmark/tasks/design_race.py`, section 10). `docs/missions.md`.
  149 tools.
- **Transactions commit in one call (agent.il 1.5.0; ROADMAP layer 2).**
  `tx_commit` sends the whole plan to Virtuoso as one SKILL call
  (`ag_txCommit`; a plan over 1,200 characters goes in parts, `ag_txPlan`,
  sent together). Virtuoso refuses it, writing nothing, if a part went
  missing, an instance or parameter does not exist, a value is not what
  `tx_begin` saw (`STALE`) or the cell has unsaved edits; otherwise it sets
  every value, reads every one back once all callbacks have run, and saves
  once, or puts every value back. What counts as the value asked for is
  `verify.compare`'s rule, written again in SKILL (`ag_sameValue`,
  `ag_siNumber`) and held to it by a test (486 values; every pair of 191 of
  them, 36,481 pairs); each value is checked again on the laptop. `tx_begin` reads
  through the schematic mirror; a plan that would leave a matched
  differential pair mismatched is refused unless `allow_unmatched=true`
  (`tx_diff` warns); staging a parameter again replaces it; a retry after a
  lost answer is safe and is reported committed when the first one landed;
  `tx_revert` goes in one call too. An older agent.il, a value a plan cannot
  carry, `revert_on_failure=false` or `transactions.one_trip=false` (a new
  setting, 87 in all) take the path of a call per change. The self-test
  gains a `transaction` check (18 in all), and `status()` a `transactions`
  block. Measured on the stand-in (`benchmark/tasks/transactions.py`,
  REPORT section 8): 50 changes over a 20 ms round trip committed in
  27.7 ms in one call and one save, against 2,325 ms, 101 round trips
  and 51 saves a change at a time. `docs/transactions.md`; not yet run
  on a real Virtuoso (checklist 7v).
- **`get_instance` mirrored, and a change stamp that spares reading the
  cell (agent.il 1.4.0).** `get_instance` is kept and checked like a whole
  cell (`ag_instSync`); `fresh=true` reads it. A check can now be answered
  without reading the cell in Virtuoso: when the view's files (names, sizes,
  times) are as they were at the last full comparison, the cellview has no
  unsaved changes, what is open is known to equal the disk, and the newest
  file is at least 5 s old, Virtuoso answers `MIRROR same N stamp`;
  otherwise it reads and compares the text as before. Every copy is still
  compared in full at least every `mirror.stamp_s` (60) seconds and on
  `fresh=true`. Two of the SKILL pieces it rests on (`modifiedButNotSaved`,
  `stringToTime`) were not found in the documentation we could read, so the
  stamp is used only on a release where `skill_selftest`'s new stamp check
  passed with the loaded agent.il (`mirror.stamp_needs_selftest`, on by
  default). The self-test gains two checks (mirror, stamp; 17 in all), and
  `tests/test_stamp_rules.py` checks the rules against 5,000 random
  histories: no stale answer, each rule needed, and one known limit (another
  program writing in the same second as Bifrost's save, at the same size).
  Measured on the stand-in (REPORT section 7): in the 90-read review
  Virtuoso read the cell 16 times with the stamp, 30 without it and 90 with
  the mirror off; the same review of one instance took 661 ms with the
  mirror and 2,056 ms without it over a 20 ms round trip.
  `docs/mirror.md`, checklist 7u.
- **The schematic mirror: reads answered on the laptop.** Each cell read
  whole is kept with the version Virtuoso gave it, and agent.il keeps the
  same lines for the session (`ag_schSync`, agent.il 1.3.0). A read is
  answered from the copy with no call while its last check is under
  `mirror.trust_s` seconds old (10) and no tool that could change a design
  has run since; otherwise one call checks it, and Virtuoso answers one
  line if the cell is unchanged or the whole cell if not. The text is
  compared, not a checksum. `fresh=true` on `get_schematic`,
  `analyse_circuit` and `review_schematic` checks first; every answer says
  how old its check is. An older agent.il turns it off and reads go to
  `ag_getSch` as before. `docs/mirror.md`. Measured on the stand-in
  (`benchmark/tasks/mirror.py`, REPORT section 7): a 90-read review of a
  20 kB cell took 659 ms with it and 2,095 ms without over a 20 ms round
  trip (726 ms and 2,336 ms in the first run, with agent.il 1.3.0).
- **`skill_batch`: several SKILL calls in one round trip.** Calls that do
  not depend on each other's answers go together: over the SKILL relay they
  share one round trip instead of one each (`Ciw.run_many` over
  `SkillRelay.call_many`); without it they are typed one at a time. Each is
  still its own checksummed call with its own token and status, vetted and
  journalled as `skill_run` does one, and Virtuoso runs them in order. One
  refused expression stops the batch before anything is sent. A call whose
  answer the relay lost may have run and is not sent again (`[relay_lost]`);
  the calls after a failure are not sent (`[not_run]`). At most 100 a batch.
- **The TCP relay, a fast channel where SSH is closed.** `tcp_relay` types
  `ag_tcp.py` onto the design server through VNC and starts it on request
  (confirm=true): TLS with the certificate pinned by a fingerprint read back
  exactly over the pixel channel, a 128-bit token made on the server and never
  typed, one client, three failed logins or an idle timeout end it. Commands,
  reads and verified writes use it as the `tcp` transport, and `skill_relay`
  carries SKILL over it when SSH is closed. `docs/tcp-relay.md`.
- **A SKILL call that a relay delivered and lost the answer to is no longer
  typed again** (it may have run, and a second run could repeat a change): it
  ends in `[relay_lost]`. Only a call that certainly did not reach Virtuoso is
  typed; the bridge now checks the helper before each line to tell.
- **The SKILL relay: SKILL over SSH with nothing listening.** `skill_relay`
  has Virtuoso start `ag_relay.sh` as its own child and keeps one SSH channel
  open to it; each SKILL call is the same checksummed `ag_rq` line, in one
  round trip, with every line of the answer at once, through two named pipes
  only the account can open. A call it cannot carry is typed. `docs/relay.md`.
- **Symbolic small-signal analysis.** `small_signal` solves a schematic's
  small-signal model for Vout/Vin with sympy (optional extra `symbolic`):
  matched devices share symbols, supplies and bias inputs are AC ground, and
  with the operating point every pole and zero is computed exactly with the
  shortest formula within 10 % of it, the DC gain with its formula, and the
  model's unity-gain frequency and phase margin. `examples/ocean/oppoint.ocn`
  also writes `cdb` and `csb`.
- **A self-validating, release-adaptive SKILL layer.** `skill_selftest` maps
  what agent.il needs from Virtuoso (63 functions over 52 procedures), asks the
  running release which are defined, reads their documented arguments from its
  SKILL Finder, and, with `behaviour=true`, runs the writing procedures end to
  end on two cells in scratch. The record is kept per release; `Ciw.run`
  refuses a call that cannot work there before typing it, and `copy_cell`
  rebuilds from a manifest where the release cannot copy. `skill_compat`,
  `/bf-selftest`, `bifrost selftest`, `safety.skill_gate`; `docs/selftest.md`.
- **Seven commands for what 3.1.0 built** (`/bf-topology`, `/bf-bench`,
  `/bf-corners`, `/bf-gmid`, `/bf-drc`, `/bf-maestro`, `/bf-optimise`), with
  `/bf-verify` extended to the ledger and the layout tier and `/bf-size`
  routing to topology before sizing and to gm/ID when a number has to be right
  rather than directionally better. The skills had kept up with the server;
  the commands had not, so most of what the server could do had no way in.
- **Two guards against that drift.** A tool no skill or command mentions fails
  the build unless it is listed as a primitive nobody drives directly, and a
  skill no command leads to fails the build. The exclusion list is checked in
  both directions so it cannot quietly absorb a real capability. Both guards
  are mutation-tested.

- `docs/ngspice-backend.md`: a sketch of running the transport-independent
  design layer on ngspice with an open PDK (SKY130 first).
- **Step response, distortion and noise measures.** `slew_rate_v_per_s`,
  `settling_time_s`, `overshoot_pct` and `thd_pct` over a stated window of the
  transient; `noise_out_vrms` over a stated band and `noise_in_v_per_rthz` at
  a stated frequency, from a noise analysis. Settling needs its percent from
  the spec; THD is refused unless the window holds a whole number of periods.
- **PSRR and CMRR from one bench** (`rejection_script`, `summarise_rejection`).
  A planned bench now sets every AC magnitude and phase through design
  variables, so one script drives it differentially, in common mode and from
  each supply in turn; the drive is written into each row, and a failed drive
  is never a pass. Results go to the verification ledger like the other
  checks.

- **gm/ID lookup tables and sizing from them** (`gmid_characterise`,
  `load_gmid_table`, `gmid_explore`, `gmid_size`). One device is swept in a
  generated netlist on the designer's own models (VGS at each length, VDS and
  VSB), and its operating point comes back as a table; sizing reads current
  density, gm/gds, fT, VGS and VDSAT at the chosen gm/ID and gives W. Lengths
  are never interpolated, a gm/ID the device does not reach is refused, and
  a width far from the characterised one is flagged. The table stays on the
  EDA machine and in the session, never in a local file. `gmid_size` returns
  the plan entry `check_operating_point` checks the built circuit against.

- **DRC and LVS with the designer's Calibre deck** (`drc_run`, `lvs_run`,
  `read_drc`, `read_lvs`). One generated shell script streams the layout out
  with `strmout`, netlists the schematic with `si` for LVS (or takes a CDL
  that exists), writes the control file (the run's statements, the deck's
  switches, then `INCLUDE` of the deck) and runs Calibre in the background,
  in its own directory under the agent's home; it reads the library and
  writes nothing in it. The readers cut the reports down on the EDA machine
  with read-only commands, wait for the run to finish, and never call a run
  clean when the deck did not compile or the stream-out wrote nothing.
- **Maestro (ADE Assembler)** (`maestro_read`, `maestro_run`,
  `maestro_results`). Reading loads generated SKILL in the CIW that opens the
  view read-only and lists its tests, analyses, outputs, global variables and
  corners; any query a release does not answer is named. A run is a separate
  batch Virtuoso in the background that opens the setup, runs it, waits and
  exports the Outputs view as CSV; it saves a history into the view, so it is
  refused outside the write allowlist. Results give every output at every
  corner, Maestro's spec and pass/fail, the designer's own limits, and name
  any corner with no value.
- **A fenced optimiser for final fine-tuning** (`optimise_start`,
  `optimise_step`, `optimise_status`). Refused unless the ledger has the
  block cleared through block alone. It moves only design variables within
  the designer's bounds (at most six), by a deterministic Hooke-Jeeves
  pattern search: each round is one OCEAN script of the best point's
  neighbours and the last good move repeated. Less spec violation wins
  first, then the designer's objective (or centring), then margin; a failed
  run is never better. It ends in a proposal, never a write, and flags a
  result on a bound. On a test function with a known optimum it lands within
  5 % of it.
- The ledger has a **layout** tier (DRC and LVS) between block in context and
  integration.
- **Corners across several machines** (`farm_hosts`, `farm_add_host`,
  `farm_remove_host`, `farm_plan`, `farm_run`, `farm_status`,
  `farm_collect`; `farm.py`, config section `farm`). Each machine is its own
  transport stack, reached through the design server's own channel, by ssh
  run on the design server (nothing opened from outside), or by ssh from
  here. A machine is only used if it runs a command, finds the simulator and
  shares the simulation directory both ways, proved with a nonce read there
  and an acknowledgement read back here. A plan is sized by the licences
  lmstat reports free now, less `farm.leave_free` for the team, and is
  refused with nothing to spare; a launch re-reads the licence server and
  holds back shards that would take tokens others need. Corners are dealt
  round-robin across shards so no machine gets all the slow ones. The
  collated table names the host and the read channel on every row, a
  planned corner with no result is status=missing and never a pass, and the
  summary is the same worst-case report as `summarise_corners`. Monte Carlo
  is deliberately not split: shared seeds would duplicate samples.

### Fixed

- A mission scaled a timed round's time to the next round's runs, as if
  all of it were the runs'. Part of a round's time is fixed (OCEAN
  starting, the netlist, the models loading), so after a small round a big
  one seemed to need far longer than it did: in race task 4 a 10-run
  search round of about 0.2 s made a 1,250-run round of 0.67 s seem to need
  25 s, each sampling round waited up to 23 s to be read, and the mission
  took 158 s against about 10 s for every other lane. With OCEAN's start-up
  on Virtuoso it would have waited an hour. A round is now expected to
  take the shorter of the last timed round's time and that time scaled to
  its runs (a bigger round takes at least as long, a smaller one at least
  its share), and the looks back off from there; the bound on a round
  found at its first look is kept (`Mission._expected`,
  `tests/test_mission.py`).
- A round a mission found finished at its first look took at most that
  long, maybe far less, yet it was taken as the round's time. When rounds
  change size, as a high-sigma mission's do (17 and 5 exploring runs, then
  250 samples), a round of 5 read at the shortest wait made each of the
  next 250 runs seem that slow: with runs of a millisecond, each 250-run
  round was first looked at up to 2.7 s after it ended. Such a time now
  only lowers the estimate, and the next round is first looked at no later
  than 1.5 times it; rounds of one size are timed as before
  (`tests/test_mission.py`). (Superseded by the fix above, which keeps its
  bound.)
- A mission timed each round up to the end of the look that found it
  finished, so the look's own time counted as the round's. On rounds
  shorter than about ten looks (short simulations, a slow channel) the
  estimate climbed to ten looks' time and every round was read late: in
  the sizing race over a 20 ms round trip, rounds of about 0.2 s were read
  a median 0.83 s after they ended. A round is now timed to the start of
  that look (`tests/test_mission.py`).
- `mission_status(wait_s)` looked at the mission once a second, so its
  reply came up to a second after the mission reached a checkpoint, ended
  or was stopped. It now waits on the mission itself (`Mission.wait`, off
  the event loop) and answers at once; the second only paces the progress
  reports (`tests/test_mission_tools.py`).
- Every script a tool wrote went up typed into the terminal over VNC, even
  with SSH up: `bo_start` and `bo_step`'s rounds, `optimise_*` and
  `high_sigma_*` rounds, `testbench_script`, the corner and Monte Carlo
  scripts (all through `_put_script`), and `build_testbench`, the DRC and
  LVS runs, `maestro_read`, `maestro_run` and `gmid_characterise`. They now
  go through `Session.put_remote`, as missions already did: the fastest
  channel that can write the file, checked by reading it back, typing
  last (`tests/test_transport.py`).
- Sixteen tools read their result files over the pixel channel whatever else
  the session had: `bo_step`, `optimise_step`, `high_sigma_step`,
  `check_sim_log`, `read_sim_table`, `summarise_corners`,
  `summarise_monte_carlo`, `summarise_rejection`, `surrogate_learn`,
  `compare_to_model`, `load_gmid_table`, `maestro_read`, `psf_summary`,
  `measure_ac`, `check_operating_point` and `read_output`. So an agent
  stepping a sizing by hand had each round's log and table typed and read
  as pixels even with SSH up. They now read through `Session.read_remote`,
  as missions and `read_remote_file` already did: the fastest channel that
  can serve the file, the pixel channel last. `psf_summary` and
  `read_output` say which channel read the file (`read_via`) instead of
  the pixel frames it took (`tests/test_transport.py`).
- The schematic mirror could answer a read from its copy just after a write
  made inside the same tool: `skill_selftest` reads the cell right after
  `set_param` to compare a copy, and over a fast link would have read the
  old value and marked `ag_copyCell` broken. Any SKILL call but a known read
  (`mirror.READS`) now ends the trust as it is sent (`Ciw.on_call`).
- A multi-page answer read to its end (`get_schematic` and every other
  `all_pages` read over VNC) no longer says "page 1 of N; use
  skill_page(n)": it reports the last page read, and one cut at the page
  limit says where it stopped.

- **A SKILL relay helper that stops no longer takes a newer one's pipes.**
  `ag_relay.sh serve` removed the pipes whenever it stopped, even if a newer
  serve (a second Virtuoso of the same account) had made them since, which
  cut that Virtuoso's relay off and sent its calls back to typing. It now
  removes them only while `serve.pid` names it. Its watcher, which looks
  every 5 s for Virtuoso, now ends with it: a serve killed outright left the
  watcher running until Virtuoso exited, which then signalled the serve's old
  process number, possibly another process's by then.
- **SSH no longer breaks commands that need confirm.** `run_command` passed
  `confirm` to `SshLink.run`, which has no such argument, so `shell_run`,
  SOS check-out and check-in and node migration all failed whenever SSH was
  the working channel. The confirm rule is now applied before a channel is
  chosen, so SSH cannot skip it either.
- **`~` means home over SSH.** The default directory is `~/.bifrost`; the
  tilde was quoted in the `cat` and checksum commands and passed to SFTP
  as is, so reads and write checks there failed, and a failed read benched
  SSH for the rest of the session.

### Changed

- **A file read over SSH takes three round trips, not five.** It asked the
  file's size, read it, then read once more past the end to find the end,
  and waited for the close. It now reads exactly the size the server gave
  and does not wait for the close of a file it only read; the SSH link
  sends each request at once (`TCP_NODELAY`, as OpenSSH does for
  interactive sessions and as the SKILL relay did on its own channel), so
  a request sent just after another does not wait for the first to be
  acknowledged. Over a 20 ms round trip, measured on the benchmark rig: a
  read went from 108 ms to 65.5 ms, and a script written and checked by
  reading it back from 174 ms to 110 ms. Every tool that reads a result
  file, and a mission's look at a round, gains from it
  (`tests/test_transport.py`).
- **Reading a large cell's structure is faster.** `Circuit.from_netlist`
  found the nets a diode-connected device drives by checking every net
  against every device, and `differential_pairs` compared every two
  transistors; on a cell of 280 transistors that was about 26 ms and 10 ms.
  Both now group first (by drain, by kind and source net): about 2 ms and
  0.1 ms, with the same answers (a test holds `differential_pairs` to the
  device-against-device definition over 300 random cells). The matched-pair
  check of a transaction no longer copies the circuit: it finds the pairs
  once and compares again only the matched pairs a plan touches. Every tool
  that reads a cell as a circuit (`analyse_circuit`, `review_schematic`,
  sizing, `tx_begin`, `tx_commit` and others) gains from it.
- Author metadata: Nithin Purushothama in the package, the plugin manifest
  and the README.
- **`skill_bootstrap` no longer retypes what is already there.** `ag_px.sh`
  and `agent.il` are compared with the copies on the box by size and checksum
  and kept if they match, so every session after the first starts in seconds
  rather than about two and a half minutes. `reupload=true` types them anyway.
- **Uploads learn how fast the link takes typing.** Each chunk that verifies
  first time makes the next one faster (down to 4 ms a key); a mismatch slows
  it down and the session never again goes as fast as a speed that failed. The
  speed that worked is kept in the config for the next session and forgotten
  on a reconnect. Only the base64 body is sped up; every chunk is still
  checksummed, so a speed that is too high costs a retyped chunk, never a
  wrong byte. `upload.adaptive=false` turns it off.

## [3.1.0] — 2026-12-04

The four gaps that 3.0.0 documented, built before the first real-Virtuoso
validation pass (the user's decision of 2026-12-04). Like the rest of the
SKILL and OCEAN layer, none of it has run on a real Virtuoso yet; checklist
sections 7d to 7f in `docs/manual-test-checklist.md` cover it.

### Added

- **`topology_options`** (H3): two or three ranked topologies for a block spec,
  each with its reasons, costs, risks and what to verify first, and every
  structure that cannot meet a hard limit with the number that rules it out.
  First-order estimates from generic, overridable assumptions; no process data.
- **`choose_topology`**: records the designer's pick and reason as a decision
  in the audit record.
- **Testbench tiers (H2)**: `plan_testbench`, `build_testbench`,
  `testbench_script`, `read_sim_table`. Ideal analogLib sources first, then the
  chip's real cells. Every stimulus value comes from the spec; none is
  invented. The bench is built in the scratch library by a new SKILL
  procedure, `ag_makeBench`, from a data file that is never evaluated: wire
  stubs and net labels, no clicking, no overwriting. It is read back and every
  connection compared with the plan.
- **Generated OCEAN with a results table** (`ocean.py`): measuring happens in
  the simulator, and one line per run comes back through the exact channel.
  A failed run is `status=error`, a failed measure is `nan`, a transient still
  moving at the end of the run is withheld, and the table's header carries
  what is needed to read it in a later session. Custom measure expressions
  may not call the shell, the filesystem or the evaluator.
- **PVT corners**: `pvt_script` writes one OCEAN script for every combination
  of process corner, temperature and supply, refused beyond `max_runs`, with
  one row per corner saying which it was; `summarise_corners` gives each spec
  metric's worst value, corner and margin. A corner that did not complete is
  never a pass. Each supply of a bench is now a design variable (`v_<pin>`),
  and power is worked out with each run's own supply voltage.
- **Monte Carlo**: `monte_carlo_script` (OCEAN `monteCarlo`, one row per
  iteration, nothing interpolated) and `summarise_monte_carlo`: distribution,
  sigmas to each limit, and yield per metric and jointly with a one-sided
  Clopper-Pearson lower bound. Failed iterations are excluded and called out.
- **The verification ledger**: name the block (`block=`) and
  `review_schematic`, `check_operating_point`, `read_sim_table`,
  `summarise_corners` and `summarise_monte_carlo` record their results by tier.
  `verification_status` says how far each block is verified (every tier below
  cleared), what to run next, and flags a result standing on a tier not yet
  cleared. `record_tier` records the designer's own statement (a finding
  accepted as deliberate, a check run by hand), marked as theirs. The record
  is the session journal, so it survives a restart and is in the audit report.
- **Integration against the system model**: `compare_to_model` compares the
  assembled system's numbers with the designer's model, each within the
  tolerance they give (none is assumed), and locates a difference from the
  ledger: blocks not verified in context first, then the interfaces.
- `summarise_monte_carlo(min_yield=...)` judges the yield's lower bound
  against the designer's target.
- `agent.il` 1.2.0: `ag_makeBench` and its helpers.

### Fixed

- An editable install made `skill_bootstrap` type a stale packaged copy of
  `agent.il` rather than the checkout's `skill/agent.il`.
- `examples/ocean/oppoint.ocn` could not have run under `run_ocean`: it read
  the instances from `hiGetCurrentWindow()`, which is nil under
  `ocean -nograph`; it used `return()` outside a `prog`; and it passed `OP()`
  instance names without the leading `/`. It now opens the schematic, and the
  example scripts are statically checked in the tests.
- `docs/manual-test-checklist.md` expected an `agent.il 1.0.0` banner; the
  banner prints `ag_version`.
- The README implied the SKILL layer had run on some Virtuoso releases. It has
  run on none yet.

### Still missing

- None of the SKILL, and none of the generated OCEAN, has run against real
  Virtuoso.
- 703 unit tests, 30 integration tests.

## [3.0.0] — 2026-12-04

Aligned to the design-down / verify-up flow, and the verification tiers it
asks for that were missing.

### Added

- **`check_operating_point`** — the flow's "regions, gm/ID as planned" tier.
  Every device's region, gm/ID against the role it plays or against an
  explicit plan, and whether it has headroom left for the slow corner. Reads a
  plain table written by `examples/ocean/oppoint.ocn`, rather than PSF op-point
  structs whose layout varies by version.
- **The H4 sizing rules as checks**: load gm two to three times below the input
  pair's, and long channels in current mirrors. Checked, not remembered.
- **`check_sim_log`** and `settled()` — the monitor. Alive, converged, settled?
  Asked of every run before a number is read, because a result from a run that
  did not converge is plausible and will be defended in a review.
- **`propose_sizing`** — a goal (gain, bandwidth, noise, matching, headroom,
  power, or fix) in; concrete `(instance, parameter, value)` changes out, each
  with first-order effect estimates and an explicit statement of what gets
  worse. "fix" turns the review's own findings into changes.
- **`plan_sweep` and `pareto_rank`** — generate candidates and keep the ones
  that are real choices, so a trade-off is explored rather than guessed at.
- **`audit_report` and `audit_export`** — the H1 recorder. Each decision with
  its reason, numbers attributed to their file, a digest over the record
  (HMAC with `VV_AUDIT_KEY`, SHA-256 without), and a replay script: the same
  changes as plain SKILL with each previous value in a comment.
- **docs/design-flow.md** and a diagram mapping every step of the flow to the
  tool that implements it, and naming the two tiers that are not built.

### Fixed

- The simulator-log error scanner used a capturing group, so it collected the
  word "ERROR" instead of the line it appeared on.

### Still missing

- Topology options (H3), testbench tiers (H2), PVT and Monte Carlo,
  integration against a system model.
- None of the SKILL has run against real Virtuoso.
- 496 unit tests, 30 integration tests.

## [2.1.0] — 2026-12-04

Reach. Most of what a bridge with SSH can do that this one could not was a
shell command rather than a SKILL call -- and it turns out a VNC desktop is
perfectly capable of carrying a shell.

### Added

- **`shell_run` and `shell_capture`.** A command runs on the EDA box with its
  output redirected to a file, the remote side blocks until it finishes, and
  stdout, stderr and the exit status come back byte-exact through the pixel
  channel. SOS check-in and check-out, GDS streaming, log inspection and
  existing site scripts all become reachable without SSH.
  Commands that plainly only read run straight away; anything else needs
  `confirm=true`; a short list (`rm -rf`, `mkfs`, `dd if=`, `shutdown` and
  friends) is refused outright. `find -exec` and `xargs` are treated as
  writing, because their first word is not what they do.
- **`get_hierarchy`** walks a design hierarchy with caps on depth and node
  count, and says when it hit one rather than truncating silently.
- **`get_layout`** returns layout instances, the cell boundary and a shape
  count per layer-purpose pair.
- **`get_symbol`**, **`get_cell_properties`** and **`virtuoso_version`**.
- **Machine profiles** (`profile_save`, `profile_use`, `profile_list`,
  `profile_delete`). Calibration belongs to one desktop layout, so anyone
  with two design servers needs two of everything; a profile is that set
  under a name.
- **A `bifrost` CLI**: `doctor` checks the dependencies, `check` runs the
  static SKILL checks (useful in CI, where agent.il cannot be executed),
  `status`, `profiles` and `connect`.

### Fixed

- `ag_hierWalk` used `return()`, which in SKILL only works inside a `prog`
  block; inside a `procedure` it raises at runtime, which over this link
  looks like the call simply vanishing. The static checker now refuses
  `return()` anywhere in the SKILL, and caught an unbalanced parenthesis in
  the same function.

### Notes

- The new SKILL reads cannot be executed in CI. `ag_getHier` in particular
  relies on SKILL's dynamic scoping for its recursion state; it is on the
  manual checklist.
- 423 unit tests, 30 integration tests.

## [2.0.0] — 2026-12-04

The point of this release is that an agent should be able to reason about a
circuit, not just call functions on one.

### Added

- **Circuit recognition** (`analyse_circuit`). An exact netlist is turned into
  a labelled circuit: differential pairs with their matching state, current
  mirrors with their reference and ratios, cascodes, bias nets, supplies
  (found by name or by where the bulk connections go) and output devices.
  Entirely local, so it costs no round trips.
- **Automated design review** (`review_schematic`). Ranked findings for the
  mistakes that cost silicon: unmatched differential pairs — including the
  case where total widths are equal and only the finger split differs, which
  a parameter dump hides — mirror ratios built by changing finger width
  instead of device count, awkward non-integer ratios, minimum-length devices
  in analog roles, floating gates, open terminals, odd bulk ties and
  asymmetric loading. Each says why it matters and what to check, and none is
  phrased as a verdict, because deliberate asymmetry is normal.
- **Transactional edits** (`tx_begin`, `tx_stage`, `tx_diff`, `tx_commit`,
  `tx_revert`, `tx_list`). A change set snapshots the cell, applies each
  change with a verified readback, and rolls the whole set back if any one
  fails. A rollback that itself fails is reported loudly as a state needing a
  person, rather than quietly.
- **Measurement-gated loop** (`psf_summary`, `measure_ac`,
  `compare_measurements`). PSF ASCII parsing, AC measurements (DC gain, -3 dB
  bandwidth, UGBW, phase and gain margin) validated against analytic
  single- and two-pole responses, spec checking, and a before/after comparison
  that says which metrics improved and which regressed.

### Notes

- The PSF parser is written against the documented format and tested on
  synthetic files; check your first real result by eye with `psf_summary`.
- 358 unit tests, 22 integration tests.

## [1.1.0] — 2026-12-04

Three ideas taken from [virtuoso-bridge-lite](https://github.com/Arcadia-1/virtuoso-bridge-lite)
by Zhishuai Zhang and colleagues, which solves the same problem where SSH is
available. With thanks.

### Added

- **Readback verification on every write.** `set_param` now re-reads the value
  from the database and compares it with what was asked for, reporting
  `verified`, `normalised`, `MISMATCH` or `unverified`. A CDF callback that
  clamps or overrides a value is no longer indistinguishable from success.
  Comparison is engineering-notation aware (`2.4u` equals `2.4e-06`) but
  refuses to guess at genuinely ambiguous suffixes such as a bare `M`, which
  means milli to Spectre and mega to some CDF forms.
- **`verify_ciw`**, which proves the window at `ciw_input` really evaluates
  SKILL before anything is typed into it, using an errset-wrapped probe that a
  shell rejects and an editor merely inserts. `load_skill` now refuses to run
  until it passes, unless given `force=true`.
- **Diagnosis on timeout.** A call that times out now says whether a dialog
  appears to be open on the remote desktop, instead of leaving a modal form
  looking exactly like a slow machine.

### Fixed

- `ag_page` published the requested page and was then immediately overwritten
  by `ag_rq` with its own return value, because writing a page did not set the
  "already emitted" flag.

### Changed

- The prior-art section now carries an honest comparison against
  virtuoso-bridge-lite and skillbridge, including when to use them instead.

## [1.0.0] — 2026-12-04

First release.

### Added

- MCP server (`bifrost-mcp`) with 38 tools covering connection,
  calibration, file transfer, SKILL evaluation and high-level design verbs.
- Exact pixel read-back channel: the remote side paints bytes as coloured
  terminal cells, the client decodes them from the RAW-encoded framebuffer with
  a POSIX `cksum` per frame. Automatic palette and geometry calibration, a
  per-frame sync row, and automatic fallback from 4 to 2 to 1 bits per cell.
- Self-locating signal bars, which make an exact read possible before anything
  has been uploaded — used to read checksums and terminal geometry during
  bootstrap without OCR.
- Resumable, checksum-verified file upload by typed base64 heredoc, with
  rollback and retype on mismatch and recovery from a wedged heredoc.
- `skill/agent.il`: read, inspect, size and check helpers, an allowlisted write
  path with CDF callbacks, a paginated output protocol, and a replayable
  journal. No delete calls anywhere.
- Per-call Adler-32 checksums so a keystroke lost in transit is reported rather
  than evaluated.
- Safety rails: scratch-library allowlist, confirmation on mutating tools, dry
  run, rate limiting, an emergency stop, and strict name validation that makes
  SKILL expression injection impossible.
- Claude Code plugin with the operating procedure as a skill, including analog
  sizing guidance.
- 227 unit tests needing no display, and 20 integration tests against a live
  Xvnc rig.

### Known limitations

- `dbCopyCellView`'s argument order has varied between Virtuoso releases;
  verify once on your site's version (manual checklist item 7).
- Throughput is what typing allows: ~2 minutes to bootstrap, ~1 s per call,
  ~5 kB per exact read.
- OCR is a convenience channel only and is never used as the basis for a write.
