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

141 tools · 1,300+ unit + 30 integration tests · 8 skills · 17 `/bf-*` commands. The plugin also ships as a Gemini CLI extension (`gemini/`); any MCP client and model works (`docs/any-agent.md`).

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

### 3. A fifth transport — considered and deliberately not built
A bootstrapped TCP relay: type a small server onto the EDA box, connect to
it. Not built because it opens a **listening service on a corporate EDA
machine**, which is what a security scan finds and an account gets suspended
over — and it would undercut the sanctioned-access conversation the owner is
having with the foundry and Cadence. Build it only if the owner asks
explicitly, knowing that.

## Open, needing the owner

1. ~~Make the repo public.~~ Done by 2026-12-05 (BACKLOG item 1).
2. **Validate against real Virtuoso.** *Still the most important item.* None
   of the 52 SKILL procedures, none of the generated OCEAN, no DRC/LVS, no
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
BACKLOG items 31 and 32 say what is left. For Channel v2 (session A): on the rig, 4-bit cells were faster than 8-bit for every payload measured (an 8-bit frame took about twice as long), yet calibration switches to 8 bits when it proves them; see `benchmark/REPORT.md` section 4.

## In progress: the competitor comparison over SSH (session B, 2026-12-05)

The owner wants measured numbers against virtuoso-bridge-lite and skillbridge
over SSH (not the pixel channel), and the result on the website. Only the
OTA design tasks are wanted: the LDO and comparator are dropped (owner,
2026-12-05). State when the session ran out:

* **Built, not yet run to the end:** `benchmark/competitors/` with
  `bench.py` (the timing harness), `standin.py` (plays Virtuoso's side of the
  two daemons' pipe and answers each SKILL request at once) and `delay.py`
  (a TCP forwarder that adds a fixed delay, for a 20 ms round-trip condition).
  Each tool runs its own unmodified code: Bifrost `SshLink` (paramiko and the
  ssh binary), virtuoso-bridge-lite `SSHRunner` (OpenSSH ControlMaster and
  paramiko), its tunnel, daemon and `VirtuosoClient`, skillbridge's server and
  `Workspace` through `ssh -N -L` in both socket modes. Every result is
  checked (command output, SHA-256 of files, exact SKILL replies).
* **Setup it needs** (the container is gone; redo it): a local sshd on
  127.0.0.1:2222 for a user `eda` with an ed25519 key
  (`~/.ssh/bench_key`), the stock host keys in `/etc/ssh`, sshd pinned with
  `taskset -c 2,3`; checkouts of virtuoso-bridge-lite at 78a616f
  (github.com/Arcadia-1/virtuoso-bridge-lite) and skillbridge 1.8.0 at
  48f625c (github.com/unihd-cag/skillbridge) installed in one venv with
  `server/` (editable) and paramiko. Then
  `taskset -c 0,1 python benchmark/competitors/bench.py --vbl <checkout> --skillbridge <checkout>`
  writes `benchmark/results/competitors.json`. Try `--cold 2 --repeats 3 --repeats-big 2` first.
* **Smoke-run numbers (loopback, 2 to 3 repeats, not for publication):**
  connect plus first command about 190 to 260 ms for all four SSH
  configurations; a short command 5.6 ms (Bifrost paramiko), 16 ms
  (virtuoso-bridge-lite ControlMaster), 53 ms (its paramiko), 238 ms
  (Bifrost ssh binary: a new connection every call, no ControlMaster);
  1 MB download 19 to 55 ms (Bifrost paramiko) against 23 to 26 ms; 100 kB
  upload 108 to 111 ms (Bifrost paramiko, verified by an md5 read-back)
  against 25 to 34 ms (not verified). Find where Bifrost's 100 kB SFTP upload
  spends its time (likely unpipelined SFTP writes) before publishing.
  virtuoso-bridge-lite's tunnel waits a fixed 1.5 s settle time
  (`start_port_forward`), so its cold SKILL connect is about 1.6 s.
* **Findings to keep:** skillbridge's server takes one client at a time with
  a listen backlog of 0, so any probe connection through the tunnel just
  before the client breaks the client (the harness now checks readiness from
  `/proc/net/tcp` and `/proc/net/unix` instead of connecting). In its TCP
  mode, every call after the first on a connection waited about 86 ms (its
  length and body go out as two small writes; Nagle's algorithm holds the
  second for the delayed ACK; measured with no SSH in between). The harness
  measures both its Unix-socket mode (its default) and TCP mode.
  virtuoso-bridge-lite's paramiko backend refuses `StrictHostKeyChecking yes`
  (OpenSSH 9.6 reports it as `true`; the backend accepts only `yes` or `ask`),
  so the harness's ssh config leaves that option at its default.
* **The smoke run completed** (both conditions, 2 to 3 repeats, 0 errors,
  not for publication). At a 20 ms round trip: a short command 51 ms
  (Bifrost paramiko), 73 ms (virtuoso-bridge-lite ControlMaster), 118 ms (its
  paramiko), 382 ms (Bifrost ssh binary); 1 MB download 250 ms against 273 to
  302 ms; 100 kB upload 386 ms (Bifrost, verified) against 82 to 90 ms; a
  short SKILL call 91 ms (virtuoso-bridge-lite), 22 ms (skillbridge Unix
  socket), 65 ms (skillbridge TCP); a 1 MB SKILL reply 370, 46 and 91 ms.
* **Next steps, in order:** (1) done; (2) the full run, both
  conditions (`--rtt 0,20`, defaults 10 cold, 30 small, 10 big); (3) a
  section 5 in `benchmark/summarise.py` (table of medians per operation and
  tool, min and max, errors, the not-available cells with their reasons, the
  notes above, and a chart), and stop `web_page()` excluding the "Against"
  section so the website shows it; (4) the README throughput row with the
  measured numbers; (5) BACKLOG row 32; (6) unit tests, preflight, site
  checks, push both repositories.
