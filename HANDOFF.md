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

144 tools · 1,300+ unit + 30 integration tests · 8 skills · 17 `/bf-*` commands. The plugin also ships as a Gemini CLI extension (`gemini/`); any MCP client and model works (`docs/any-agent.md`).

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
   of the 59 SKILL procedures, none of the generated OCEAN, no DRC/LVS, no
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

## Next, for whoever picks this up (2026-12-06)

1. **Website for the TCP relay.** In the portfolio repo
   (`src/pages/bifrost/guide.md`, section 2 on transports), add a paragraph
   on the TCP relay: what it is, that it is off until asked for, and its
   safeguards (from `docs/tcp-relay.md`). Change the tool count 143 to 144
   wherever the site states it (`src/pages/bifrost/index.astro`, the guide,
   `reference.md`), and update the unit-test count. Then run:
   `node scripts/gen-bifrost-figs.mjs --check`, `npm run build`,
   `python <bifrost>/docs/make_web.py --check dist/bifrost`. Push `HEAD:main`
   and the branch.
2. **The competitor benchmark with Bifrost's relays in the SKILL race**
   (BACKLOG 35). Rebuild the harness below. Then add the rows to
   `benchmark/competitors/bench.py`:
   - Bifrost's SKILL relay over SSH: `ag_relay.sh serve` started under a
     stand-in Virtuoso, as `tests/test_relay.py`'s `StandIn` does, with the
     bridge over the benchmark's sshd;
   - the TCP relay: `skill/ag_tcp.py` on 127.0.0.1, as
     `tests/test_tcprelay.py` starts it, for commands, files and SKILL.

   Re-run the benchmark, then `benchmark/summarise.py` (with `--web` for the
   site page). Put SKILL back into the comparison pictures now that Bifrost
   takes part, and only where it does.

## Done: the competitor comparison over SSH

Measured 2026-12-05 (56 rows, both conditions, no errors, in
`benchmark/results/competitors.json`) and written up as section 5 of
`benchmark/REPORT.md` by `benchmark/summarise.py`, as pictures first: who is
faster at each task (both conditions), then a bar panel per task, then the
full table. It compares Bifrost with virtuoso-bridge-lite on commands and
files only. SKILL calls are timed but not compared, by the owner's decision
(2026-12-05): Bifrost does not send SKILL over SSH, so it is not in that
race yet (BACKLOG 35). The pictures are drawn 700 px wide, the website's
text column, so they show at full size there. The website's benchmark page carries it as section 4; the pixel
channel section stays in REPORT.md only. Rerun with the recipe below, then
`python3 benchmark/summarise.py --web <portfolio>/src/pages/bifrost/benchmark.md`.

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
