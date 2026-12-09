# Manual test checklist

SKILL cannot be executed outside Virtuoso, so `skill/agent.il` is covered in CI
only by static checks and by a transliteration of its checksum arithmetic. This
is the list to work through the first time you point the tool at a real machine,
and after any change to `agent.il`.

Do it against a **scratch library on a non-production machine** if you possibly
can. Record the Virtuoso version you used in the PR or the issue.

Nothing here deletes anything. The worst outcome of a failed item should be an
error message.

---

### 1. The SKILL loads at all

- [ ] `skill_bootstrap` completes; both uploads report `verified: true`.
- [ ] `load_skill`, then `read_output`.
- [ ] The banner appears: `agent.il <version> loaded`, where `<version>` is
      `ag_version` near the top of `skill/agent.il`, with the out and log paths.
- [ ] No SKILL error in the CIW. (Screenshot the CIW region and look.)

*If this fails, nothing else will. The likely causes are a syntax form the
checker does not model, or `~/.bifrost` not being writable.*

### 2. The call protocol

- [ ] `skill_run("ag_ping()")` returns `status: OK` and `read_via: pixel(...)`.
- [ ] The reply's `token` matches the call (the server checks; confirm it is
      not falling back to OCR).
- [ ] `skill_run("1 + 1")` returns `2`.
- [ ] Deliberate corruption: type `ag_rq("abcd" 1 2 "ag_ping()")` by hand with
      `vnc_type`. It must report a checksum mismatch and **not** evaluate.

### 3. Reading

- [ ] `list_libs()` lists your libraries; the count matches the library manager.
- [ ] `list_cells(<lib>)` matches.
- [ ] `list_views(<lib>, <cell>)` shows `schematic` and `symbol`.
- [ ] `get_schematic(<lib>, <cell>)`:
  - [ ] one `I` line per instance, counts match the schematic window;
  - [ ] `w`, `l`, `nf` show the values the property editor shows;
  - [ ] terminal-to-net names match what you see on the canvas;
  - [ ] `PINS` lists every pin with the right direction;
  - [ ] wires and pins from the `basic` library are *not* listed.
- [ ] A hierarchical cell with 200+ instances paginates; `skill_page(2)` works
      and `get_schematic(..., all_pages=true)` returns all of them.
- [ ] `get_instance(<lib>, <cell>, <inst>)` lists every CDF parameter.

### 4. Reading files

- [ ] `cat_file("~/.bifrost/actions.log")` shows the journal.
- [ ] `cat_file` on a simulation log with long lines wraps rather than truncating.
- [ ] `read_remote_file` on a 20 kB file returns it exactly (compare an md5 you
      take by hand in a terminal).

### 5. The safety rails

- [ ] `set_param` on a library **not** in the allowlist is refused by the server
      before anything is typed.
- [ ] Set `ag_writeLibs` to something else in the CIW by hand, then call
      `ag_setParam` on a disallowed library directly with `skill_run` — the
      SKILL must refuse it too (`ERRPOLICY`). *Both layers must hold.*
- [ ] `set_dry_run(true)`, then `set_param(...)`: reports `DRYRUN`, and the
      schematic is **unchanged** (check the property editor).
- [ ] `stop()` during a long typing run halts it; `resume()` restores.

### 6. Writing (scratch library only)

- [ ] `copy_cell(<lib>, <cell>, "agent_scratch", confirm=true)` copies schematic
      and symbol; both open in the library manager.
- [ ] `set_param("agent_scratch", <cell>, "M1", "w", "<new>", confirm=true)`:
  - [ ] `before` and `after` are both reported and differ;
  - [ ] `callback ok` appears;
  - [ ] **the derived parameters updated** — open the property editor and check
        that total width or finger width moved as the PDK intends. This is the
        item most likely to find a real problem;
  - [ ] `schCheck` result is reported;
  - [ ] `saved` appears, and reopening the cell shows the new value.
- [ ] Set a parameter to something invalid (`w` to `"banana"`). It must report
      an error and must not leave the cellview half-edited.
- [ ] `check_and_save` on a schematic with a deliberate error (leave a wire
      dangling) reports the error count.

### 7. `dbCopyCellView` — the known unknown

The argument order has varied between releases.

- [ ] `copy_cell` reports `schematic: copied` and `symbol: copied`.
- [ ] The copy really is in the destination library, under the destination name.
- [ ] If it reports `FAILED`, check the signature for your version and open an
      issue with the version string from `getVersion()`.

### 7b. The new reads (added in 2.1.0, never run against real Virtuoso)

- [ ] `virtuoso_version` returns a version string. Record it in the issue.
- [ ] `get_hierarchy` on a cell three or more levels deep returns a tree whose
      indentation matches the real hierarchy.
  - [ ] **This one is the most likely to fail.** `ag_hierWalk` is a nested
        procedure that relies on SKILL's dynamic scoping to share `count`,
        `seen` and `lines` with its caller. If it raises, rewrite it to pass
        that state explicitly and open a PR.
- [ ] A hierarchy larger than `max_nodes` reports `truncated=YES` rather than
      silently stopping.
- [ ] A cell that appears twice is shown once, with "already shown" after it.
- [ ] `get_layout` on a real layout returns a sane BBOX and instance list, and
      shape counts per layer that match what the layout actually has.
- [ ] `get_symbol` lists the pins the schematic symbol really has.
- [ ] `get_cell_properties` returns without raising on a cell with no
      properties.

### 7c. The remote shell

- [ ] `shell_run("uname -a")` returns the right host, exit code 0.
- [ ] `shell_run("ls /nonexistent")` returns a non-zero exit code and the
      error text.
- [ ] `shell_run("cat <a 20 kB log>")` comes back byte-identical (check an md5
      by hand).
- [ ] `shell_run("rm somefile")` is refused without `confirm`.
- [ ] `shell_run("rm -rf /tmp/something")` is refused **with** `confirm`.
- [ ] `sos status` on a real SOS workarea returns what the command line does.
- [ ] `shell_capture` on a stream-out returns at once and the log ends with
      `AGRC=`.

### 7d. Testbenches (added after 3.0.0, never run against real Virtuoso)

- [ ] `plan_testbench` on a real block lists the pins its symbol really has.
- [ ] `build_testbench(..., confirm=true)` builds the bench; open it. The block
      sits at the origin, the sources in a row below it, and every terminal
      has a short wire with a net label. `schCheck` reports no errors.
- [ ] The build reports `verification.verified: true`.
- [ ] Each analogLib source shows the planned values in the property editor.
      **The CDF parameter names (`vdc`, `idc`, `acm`, `acp`, `vo`/`va`/`freq`,
      `v1`/`v2`/`per`/`pw`/`tr`/`tf`, `c`, `r`) are the item most likely to
      differ.** A wrong name is reported as "could not set".
- [ ] Building the same bench name again is refused and nothing changes.
- [ ] A bench in a library outside the allowlist is refused by the server,
      and by `ag_makeBench` itself (`ERRPOLICY`) when called with `skill_run`.
- [ ] With `set_dry_run(true)` the build reports `DRYRUN` and creates nothing.
- [ ] `testbench_script`, `run_ocean`, then `read_sim_table`: the table has an
      `AGRES` header, one `ROW` per run and `AGEND`, and `dc_gain_db` matches
      what the ADE calculator shows for the same run.
- [ ] A measure written to fail (a net that does not exist) reads `nan`, and
      the rest of the row is still there.
- [ ] A transient too short to settle has `final_value_v` withheld.

### 7e. Corners and Monte Carlo (added after 3.0.0, never run against real Virtuoso)

Use your own model files; do not paste their paths into an issue.

- [ ] `pvt_script` with two corners and two temperatures: the log shows four
      runs, and the table has four `ROW`s, each with `process=`, `temp=` and
      the supply variable it ran at.
- [ ] One corner's numbers match the same corner run by hand in ADE.
- [ ] `power_w` in the low-supply row uses the low supply voltage.
- [ ] Give one corner a model section that does not exist: that row reads
      `status=error` and `summarise_corners` does not report a pass.
- [ ] `monte_carlo_script` with 20 iterations runs to `AG_OCEAN_DONE`.
      **`monteCarlo`'s options (`?numIters`, `?analysisVariation`,
      `?saveData`), `monteExpr` and `iterVsValue` are the items most likely
      to differ between releases.** If the table has a single
      `run=mc status=error` row, check the log for which one.
- [ ] The table has one `ROW` per iteration, `iteration=` counting from 1, and
      the values match the Monte Carlo results browser for two of them.
- [ ] `summarise_monte_carlo` mean and standard deviation match what ADE's
      statistics show for the same run.

### 7f. The ledger (added after 3.0.0)

Pure Python over the journal, so this only confirms the wiring end to end.

- [ ] After 7d and 7e with `block="agent_scratch/<cell>"`,
      `verification_status("agent_scratch/<cell>")` shows each check with the
      file it came from, and `next` names the first tier not cleared.
- [ ] `audit_report()` lists those results under "Numbers, and where they
      came from".
- [ ] `compare_to_model` on a top-level bench's table, with model numbers you
      supply, reports each metric within or outside your tolerance.

### 7g. Step response, distortion, noise, PSRR and CMRR (added after 3.1.0, never run against real Virtuoso)

Every expression below is generated from the documented OCEAN calculator
signatures; the argument order is the item most likely to be wrong.

- [ ] `slew_rate_v_per_s`, `settling_time_s` and `overshoot_pct` on one step:
      each matches the ADE calculator's `slewRate`, `settlingTime` and
      `overshoot` on the same waveform and window. If one reads `nan`, check
      the log for an argument the release does not take.
- [ ] `thd_pct` on a clean sine matches the calculator's `thd` for the same
      window, points and fundamental.
- [ ] A bench with `{"noise": {..., "p": "/out", "n": "/gnd!"}}` runs; the
      option names `?p` and `?n` are accepted. `noise_out_vrms` matches
      `sqrt(integ(VN2() f1 f2))` in the calculator, and `noise_in_v_per_rthz`
      matches the noise summary's input-referred value at that frequency.
- [ ] A planned bench's sources show `acm` and `acp` as variables
      (`ac_inp`, `ph_inn`, ...), and ADE resolves them (the AC result is the
      same as with numbers typed in).
- [ ] `rejection_script` writes one row per drive (`mode=dm`, `cm`,
      `supply_<inst>`). Check one: drive the supply by hand in ADE (AC 1 on
      the supply, inputs AC 0) and compare the gain at the same frequency.
- [ ] `summarise_rejection` CMRR and PSRR match the same differences worked by
      hand from those gains.

### 7h. gm/ID characterisation (added after 3.1.0, never run against real Virtuoso)

Use your own device model and model file; do not paste their names into an
issue.

- [ ] `gmid_characterise` with one length: OCEAN accepts `design()` on the
      generated netlist, and the `desVar` values reach it (no "undefined
      parameter" in the log). If the netlist must declare them, say so.
- [ ] The table has a `ROW` per VGS step with `id`, `gm`, `gds`, `cgg`,
      `vth` and `vdsat` numbers, not `nan`. If every row is `status=error`,
      the operating point was not saved under `op_path`: for a subcircuit
      model find the inner device's name and pass it.
- [ ] Two points (low and high VGS) match ADE's DC operating point for the
      same device, bias and length.
- [ ] A p device: `id` comes back as a magnitude and the curve looks like the
      n device's mirror image.
- [ ] `gmid_size` for one device, built and simulated: `check_operating_point`
      with the returned `plan` finds gm/ID within a few percent of the choice.

### 7i. DRC and LVS (added after 3.1.0, never run against real Calibre)

Use your own deck on a small cell that is not under NDA if you can; do not
paste deck paths or report contents into an issue.

- [ ] `drc_run` on a small layout: `run.log` shows `stage=strmout status=ok`
      and `stage=calibre status=done rc=0`. If `strmout` needs options your
      site uses (`-layerMap`, a template file), note which.
- [ ] If Calibre refuses a duplicate `LAYOUT PRIMARY`, `DRC RESULTS
      DATABASE` or similar, the deck sets it itself; note which statements,
      so the control file can leave them out.
- [ ] `read_drc` lists the same rules and counts as Calibre RVE for that run,
      and a clean layout reads `DRC clean`.
- [ ] `lvs_run`: `si` writes the CDL (`stage=netlist status=ok`); compare it
      with the CDL from File > Export > CDL. If your PDK needs an include file
      (`cdl_include`), say so.
- [ ] `read_lvs` gives the same CORRECT / INCORRECT as the report's banner,
      and the object counts match the NUMBERS OF OBJECTS table. Break one
      connection on purpose and check the discrepancy appears.

### 7j. Maestro (added after 3.1.0, never run against real Virtuoso)

Use a copy of a maestro view in the scratch library.

- [ ] `maestro_read` lists the tests, their enabled analyses and outputs, the
      global variables and the corners as the Maestro window shows them. Any
      `not_available` entry names a query your release answers differently:
      note which (`maeGetSetup` `?typeName` values, `maeGetTestOutputs`).
- [ ] The view is not left open or locked after `maestro_read`.
- [ ] `maestro_run` in the scratch library: `status.txt` shows every stage
      `ok` and the batch Virtuoso exits (no process left behind). Note how long
      the batch start-up takes, and whether a licence is taken for it.
- [ ] `results.csv` has the Outputs view's columns; `maestro_results` gives
      the same numbers per corner as the window's Detail view, and reads
      values like `120.3M` as mega.
- [ ] Run it once with the view open in the designer's window: say what
      happens (lock refused, read-only, or a second history).

### 7k. The optimiser (added after 3.1.0)

Pure Python around the same OCEAN scripts as `testbench_script`, so this
confirms one thing only.

- [ ] On a scratch copy, set one device's `w` to a variable name (`w_in`) and
      run one optimiser round: each run's `desVar( "w_in" ... )` reaches the
      device (its operating point changes between runs), and ADE does not
      complain that the variable is undefined.

### 7l. The faster channels (never run against a real site)

Only the channels the site allows; skip the rest and say which.

- [ ] `probe_transports()` reports each channel as available or not, with the
      reason, and `transport_status()` names what serves exec, read and write.
- [ ] Shared filesystem: the probe finds the mapping (the nonce in
      `$HOME/fsprobe.txt` read locally); `read_remote_file` on a 20 kB file
      comes back exactly, and names `sharedfs`.
- [ ] SSH: with the host key already in `known_hosts`, `shell_run("uname -a")`
      names `ssh`; with an unknown key, it is refused.
- [ ] Clipboard: with cut-text forwarding on and `xclip` or `xsel` present, the
      probe's nonce arrives and a read names `clipboard`.
- [ ] `pin_transport("read", "vnc")`, then a read: it comes over the pixel
      channel; unpin and it goes back to the fastest.

### 7m. Several machines (never run on a real farm)

Two machines that share the simulation directory are enough.

- [ ] `farm_add_host(..., confirm=true)`, then `farm_hosts(probe=true)`: each
      host is usable, or says exactly why not.
- [ ] `farm_plan` sized from `lmstat`: the budget leaves `farm.leave_free`.
- [ ] `farm_run(confirm=true)`, `farm_status`, `farm_collect`: every row names
      its host, and the worst corner matches the same corner run by hand.
- [ ] `farm_monte_carlo` with 40 iterations on two hosts: each shard's table
      numbers its rows from its own `?startIter` block (1..20 and 21..40).
      If they both number from 1, `farm_collect` says the run is incomplete:
      record that, it means this release does not honour `?startIter`.
- [ ] Its mean and standard deviation match one 40-iteration run on a single
      machine with the same seed, and no `duplicated_samples` is reported.

### 7n. The overnight regression run

- [ ] `save_baseline(..., script=..., table=...)` on a verified scratch block.
- [ ] `run_regressions(confirm=true)` with nothing changed: `quiet: true`.
- [ ] Change one device in the scratch copy, run it again: the block is listed
      as regressed, naming the device that moved.
- [ ] `bifrost regress` from a terminal on the same machine prints nothing and
      exits 0 when nothing regressed (`echo $?`), and prints the report and
      exits 1 when something did. Then add it to the scheduler you use.

### 7o. Another agent

- [ ] Gemini CLI: `gemini extensions install ./gemini`, give the VNC password
      when asked, then `/bf-status`: the tools answer, and `/skills` lists the
      eight skills.
- [ ] Any other MCP client you use: `status()` answers and names the next step.

### 7p. SKILL documentation (never run against a real installation)

- [ ] `skill_doc_info()` finds the install root, names the release, and counts
      the Finder files; compare with `cdsGetInstPath()` and the IC directory.
- [ ] `skill_find("dbOpenCellViewByType", mode="exact")` gives the syntax the
      SKILL Finder window shows, with `loaded: true`.
- [ ] `skill_doc("dbOpenCellViewByType")` shows the same arguments as the
      documentation in a browser; record whether the page style was
      `chapter` or `per-function`.
- [ ] `skill_doc_search("net expression")` lists pages that do mention it.

### 7q. A schematic from a manifest (never run against a real Virtuoso)

- [ ] `manifest_from_schematic` on a small non-NDA cell gives every instance,
      parameter, net and pin you see in the schematic.
- [ ] `build_schematic` of that manifest under a new name in `agent_scratch`:
      `verification.verified: true`, and the copy netlists the same as the
      original (compare the two CDL netlists).
- [ ] With `"symbol": true` the symbol is made and its pins match the
      schematic's; place it in another schematic and check it.
- [ ] Building the same name again is refused and nothing changes; a
      library outside the allowlist is refused; `set_dry_run(true)` builds
      nothing.
- [ ] A manifest with coordinates places each instance where it says.

### 7r. The self-test and the gate (never run against a real Virtuoso)

- [ ] `virtuoso_version` on a release with no record: the note says so.
- [ ] `skill_selftest()`: the release string is the one Help, About shows;
      `summary.functions` is mostly `defined`; `documentation` is `read` when
      the SKILL Finder is installed. Record anything under `not_defined`.
- [ ] `skill_selftest(behaviour=true, confirm=true)`: all 19 behaviour checks
      pass. Open `agent_scratch/bf_selftest_<time>` and its `_cp` copy: a
      resistor and a capacitor, pins in, out, vss, R0's r is 2k, and the
      symbol has the three pins.
- [ ] If any check fails, keep the `detail`: it is the evidence that a
      procedure needs another version on this release.
- [ ] `skill_compat()` reads the same record back without typing anything
      (watch the CIW).
- [ ] Gate: edit the saved record in the config so `dbCopyCellView`'s status
      is `missing`, restart the server, and call `copy_cell` into
      `agent_scratch`: nothing is typed for `ag_copyCell`; the copy is rebuilt
      from a manifest, and the result says so and verifies. Put the record
      back (or run `skill_selftest` again).
- [ ] `bifrost selftest` from a shell exits 0 with one summary line.

### 7s. The SKILL relay (never run against a real Virtuoso)

- [ ] With SSH configured, `skill_relay("start", confirm=true)`: the CIW shows
      one typed `ag_relayStart()`; the result's ping says `read_via:
      relay(ssh, ...)`.
- [ ] `ls -l ~/.bifrost/relay` on the server: two pipes, mode `prw-------`,
      in a directory `drwx------`; `ss -lntp` shows nothing new listening.
- [ ] `get_schematic` on a 200-instance cell comes back in one call, every
      line, and matches the typed read.
- [ ] A call while a modal form is open times out and is **not** typed again:
      it ends in `[relay_lost]` (it reached Virtuoso and may have run).
      `skill_relay("status")` then says it is down; start it again.
- [ ] Kill the helper (`kill $(cat ~/.bifrost/relay/serve.pid)`): the next
      call is typed instead, since the bridge says it never reached Virtuoso.
- [ ] Quit Virtuoso: the pipes are gone within a few seconds.

### 7t. The TCP relay (never run against a real site's network)

- [ ] On a site where SSH is closed: `tcp_relay("start", confirm=true)`. The
      terminal shows `ag_tcp.py` typed and started; the token appears nowhere
      on screen and `history | tail` does not contain it.
- [ ] `ls -l ~/.bifrost`: `tcp.hello` is gone, `tcp.key` is `-rw-------`.
      `ss -lntp` shows one python3 listening on the reported port.
- [ ] `probe_transports()` serves exec, read and write over `tcp`;
      `shell_run("uname -a")` and a 5 MB `read_remote_file` come back in well
      under a second, with `transport: tcp`.
- [ ] `skill_relay("start", confirm=true)` with SSH still closed: the ping
      says `read_via: relay(tcp relay, TLS)`.
- [ ] From another machine, `openssl s_client -connect <server>:<port>` three
      times: the relay ends after the third, and the next Bifrost call falls
      back to VNC with the reason in its notes.
- [ ] Leave it idle for `idle_minutes`: the process is gone, and so are its
      files.
- [ ] If the port is blocked by the site's firewall, start says so and the
      relay is not left running on the server.

### 7u. The schematic mirror (never run against a real Virtuoso)

- [ ] `get_schematic` on a cell twice within a few seconds: the first
      answer's `mirror` says `"answer": "read"`, the second `"copy"`, and the
      CIW shows one typed `ag_schSync` only.
- [ ] Wait past `mirror.trust_s` (10 s) and read again: one `ag_schSync`,
      and the output file holds the single line `MIRROR same 1 read` (the
      stamp is not used until the self-test confirms it, below).
- [ ] Change a parameter by hand in the schematic editor (do not save), wait
      past the window and read: `"answer": "read"`, version 2, with the new
      value. Then edit again and read at once with `fresh=true`.
- [ ] `set_param` on a scratch cell, then `get_schematic`: it checks first
      (`"same"` or `"read"`, never `"copy"`) and shows the new value.
- [ ] The text is the same either way: `get_schematic` with
      `mirror.enabled` false gives the same lines as with it on.
- [ ] An agent.il older than 1.3.0 (or `ag_schSync` renamed in the CIW):
      reads still work, and `status()` says the mirror is off and why.
- [ ] `get_instance` on one instance twice: `"read"`, then `"copy"`; past
      the window one `ag_instSync`. Change that instance's parameter by hand
      and check again: `"read"`, with the new value.

The change stamp (agent.il 1.4.0), piece by piece. These are the SKILL calls
not confirmed by the documentation we could read (`docs/mirror.md`).

- [ ] `ddGetObjReadPath(ddGetObj("agent_scratch" "<cell>" "schematic"))`
      in the CIW gives the view's directory (not a file in it); `ls -la` on
      that directory lists the files the stamp counts.
- [ ] `stringToTime(getCurrentTime())` against `date +%s` on the server:
      the same within a second or two. `fileTimeModified` of a file in the
      view against `stat -c %Y` of it: the same.
- [ ] Before Bifrost has opened anything, `ag_stampInfo("agent_scratch"
      "<cell>")` says `proof not yet` and `stamp nil`. After one
      `get_schematic`: `proof t`, `files` the number `ls` shows (lock files
      left out), `age` the seconds since the newest file, `stamp t`.
- [ ] Open the cell in the schematic editor and change something without
      saving: `ag_stampInfo` says `modified t` and `stamp nil` (this is the
      `modifiedButNotSaved` attribute). Save: `modified nil`; `stamp nil`
      for about 5 s, then `t`.
- [ ] `skill_selftest(behaviour=true, confirm=true)`: the `stamp` check
      passes, and `status()` shows `stamp_off_reason` null. If it fails or
      has no verdict, keep its `detail`: the stamp stays off on this
      release, and every check reads as before.
- [ ] With the stamp on, a scratch cell not open in Virtuoso: two checks
      past the window, the second with `"checked_by": "stamp"`; then
      `touch` one of its files from a shell, wait 5 s, check:
      `"checked_by": "read"` (the files changed; the text did not).
- [ ] Bifrost's own save: `set_param` on the scratch cell, wait 5 s,
      `get_schematic`: the check reads (the files changed) and shows the
      new value; past the window, the check after that is answered by the
      stamp (Bifrost's save told Virtuoso what is open is on disk).

### 7v. Transactions in one call (never run against a real Virtuoso)

- [ ] `skill_selftest(behaviour=true, confirm=true)`: the `transaction` check
      passes. If it fails, keep its `detail`: `tx_commit` goes a change at a
      time on this release (`how: per_change`).
- [ ] On a scratch copy of a cell with a differential pair, `tx_begin`, stage
      the same new width on both halves, `tx_commit`: `how: one_trip`, one
      `ag_txCommit` in the CIW (no `ag_setParam`), both values in the
      schematic, the cell saved once (one new file time).
- [ ] The text the CDF holds is the text `get_schematic` prints: select a
      device and, in the CIW, `cdfGetInstCDF(car(geGetSelSet()))~>w~>value`
      (and a few other parameters) against its `get_schematic` line. A
      difference makes every commit refuse as `STALE`.
- [ ] Change one of the staged values by hand after `tx_begin` and save:
      `tx_commit` is refused (`STALE` with the new value), nothing changes.
- [ ] Change something by hand and do not save: `tx_commit` is refused
      (`UNSAVED`); save, commit again: it lands.
- [ ] A value the callback overrides (a width under the model's minimum, say):
      `TX ROLLEDBACK`, every value back, `clean: true`.
- [ ] Stage only one half of a matched pair: refused before anything is sent;
      again with `allow_unmatched=true`: it lands.
- [ ] A plan of 50 changes on a scratch cell with 50 instances: two calls
      (`ag_txPlan`, `ag_txCommit`); every value read back; `tx_revert` puts
      them all back in one call.
- [ ] Unplug the link after `tx_commit` is sent (or stop the relay helper):
      the error says committing again is safe; commit again once the link is
      back: "the earlier commit landed", `written: false`.

### 7w. Several calls in one typed call (never run against a real Virtuoso)

- [ ] With agent.il 1.6.0 loaded and the relay off,
      `skill_selftest(behaviour=true, confirm=true)`: the `batch` check
      passes. If it fails, keep its `detail`: calls are typed one at a time
      on this release.
- [ ] `skill_batch` with five reads (`ag_ping()`, `ag_version_info()`,
      `ag_listLibs()` and two more): one `ag_rqMany(...)` line in the CIW,
      not a line each, and each `source` ends in `batch of 5`. (The very
      first call of a session goes alone as `ag_rq`: its answer says which
      agent.il is loaded.) Time the same batch with `typing.batch` off.
- [ ] A batch whose answer fills several pages (a library with many cells,
      a large schematic): every call's answer whole and in order.
- [ ] `car(1)` in the middle of a batch: that call `ERR`, the others `OK`.
- [ ] Unplug the link while a batch is typed: the first call times out, the
      others are `[batch_answer_lost]`, and nothing is typed again.

### 8. Simulation

- [ ] `run_ocean("<a short ocean script>", confirm=true)` returns immediately.
- [ ] The CIW is still responsive while it runs (`skill_run("ag_ping()")`).
- [ ] `cat_file` on the log shows progress, and ends with `AG_OCEAN_DONE`.

### 9. The things that go wrong

- [ ] Move the AGENT_PX window. The next read fails with "the window moved" —
      not with wrong data. Re-calibrate; it recovers.
- [ ] Put a dialog on top of AGENT_PX. Same.
- [ ] Disconnect the VPN mid-session. `vnc_reconnect` recovers and the
      calibration still works.
- [ ] Interrupt an upload halfway (`stop()`), then run it again. It completes
      and verifies.
- [ ] Resize the AGENT_PX window smaller than 40×26 cells. Calibration refuses
      with a clear reason.

### 10. The designer's experience

- [ ] Their own VNC viewer stayed connected throughout.
- [ ] They could see every action as it happened.
- [ ] Nothing in a production library changed. Check modification times.
- [ ] `~/.bifrost/actions.log` is a readable account of everything that was done.
