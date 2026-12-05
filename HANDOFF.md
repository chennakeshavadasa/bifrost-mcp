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

## In progress: the competitor comparison over SSH

**State at 2026-12-05 22:15. Branch claude/session-b-learning, pushed.**

Done:
- The setup is reproducible from the recipe below and was rebuilt from
  scratch on a fresh container.
- **Full run complete**, both conditions, 56 rows, no errors, in
  `benchmark/results/competitors.json`. Numbers are in the commit message of
  3982893 and in the raw file.
- **Bifrost's upload was a real bug and is fixed** (commit 957fe5a). A
  verified 100 kB upload went from 142 ms to 4 ms at loopback. Three causes,
  each measured: unpipelined SFTP writes (88 ms against 1 ms with putfo),
  a new SFTP channel per call (46 ms when it alternates with an exec), and
  the checksum exec itself, which makes the next SFTP write pay about 43 ms
  because paramiko runs one transport thread. Below a megabyte the file is
  now read back over the same channel and hashed locally, which is both
  faster and a stronger check than trusting the far side's md5sum.

Not done, and it is the next thing:
1. **summarise.py section 5.** Everything needed is in place: the data file,
   `competitor_table()` for the how-it-works table, and the figure helpers
   (`_svg_open`, `channel_figure` is the closest model). Write a table of
   medians per operation and tool with min, max, errors and n; the
   not-available cells with their reasons from `NOT_AVAILABLE` in bench.py;
   the three findings below; a chart; and the conditions with their caveats.
   - **State the upload caveat wherever that row appears.** Bifrost's upload
     number includes verification and the others do not verify at all. The
     harness records `parts.verify_ms` and `parts.transfer_ms` for it.
   - Remove the status row `| Design tasks: LDO, comparator | not measured
     yet | |` at line 782 and say dropped by the owner.
   - Update the status row `| Against virtuoso-bridge-lite and skillbridge |
     not measured |` to measured, with the stand-in caveat.
   - In `web_page()` at line 1146, stop stripping the `Against` section;
     keep stripping only `Channels`.
2. README throughput row: it still says "not measured; no published figures".
3. Portfolio repo: regenerate the benchmark page, push, confirm the deploy.

**A caveat that must travel with these numbers.** This container has two
cores, so the SSH server, the delay proxy and the client share them. The
previous session's four-core run pinned them apart. Absolute times here run
higher than they would on a machine with cores to spare; comparisons between
tools are still like for like, because every tool ran under the same
arrangement. bench.py records which arrangement actually ran, reading sshd's
affinity from /proc rather than assuming it.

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

### Setup recipe (the container is not kept)
```
apt-get install -y openssh-server openssh-client
useradd -m eda
ssh-keygen -t ed25519 -N "" -f /root/.ssh/bench_key
install -d -m700 -o eda -g eda /home/eda/.ssh
install -m600 -o eda -g eda /root/.ssh/bench_key.pub /home/eda/.ssh/authorized_keys
ssh-keygen -A && mkdir -p /run/sshd
/usr/sbin/sshd -p 2222 -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no \
    -o PermitRootLogin=no -o AllowUsers=eda
mkdir -p /opt/bench && cd /opt/bench
git clone https://github.com/Arcadia-1/virtuoso-bridge-lite && git -C virtuoso-bridge-lite checkout 78a616f
git clone https://github.com/unihd-cag/skillbridge && git -C skillbridge checkout 48f625c
python3 -m venv venv && venv/bin/pip install -e ./skillbridge -e ./virtuoso-bridge-lite -e <bifrost>/server paramiko
```
Then, from the bifrost repo, on an otherwise idle machine (it is a timing
run, so nothing else should be using the CPU):
```
/opt/bench/venv/bin/python benchmark/competitors/bench.py \
    --vbl /opt/bench/virtuoso-bridge-lite --skillbridge /opt/bench/skillbridge \
    --key /root/.ssh/bench_key
```
About 11 minutes. Add `--cold 2 --repeats 3 --repeats-big 2` for a smoke run.
`--server-cores` defaults to 2,3 and is ignored with a note when the machine
does not have them.
