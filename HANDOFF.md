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

123 tools · 1307 unit + 30 integration tests · 8 skills · 15 `/bf-*` commands. The plugin also ships as a Gemini CLI extension (`gemini/`); any MCP client and model works (`docs/any-agent.md`).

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

### 2. Scheduling the overnight regression run
`regression.py` and `check_regression` are built and tested. What is missing
is running them without being asked.

Needs: a job that re-simulates the benches for blocks with baselines, calls
`check_regression` on each, and reports **only what regressed**. Use the
session's scheduling tools (search with ToolSearch; do not use the local cron
tools, they vanish with the session).

Report nothing when nothing regressed. A nightly mail that always arrives is
a nightly mail nobody opens.

### 3. A fifth transport — considered and deliberately not built
A bootstrapped TCP relay: type a small server onto the EDA box, connect to
it. Not built because it opens a **listening service on a corporate EDA
machine**, which is what a security scan finds and an account gets suspended
over — and it would undercut the sanctioned-access conversation the owner is
having with the foundry and Cadence. Build it only if the owner asks
explicitly, knowing that.

## Open, needing the owner

1. **Make the repo public.** Settings → Danger Zone. A session cannot.
2. **Validate against real Virtuoso.** *Still the most important item.* None
   of the 48 SKILL procedures, none of the generated OCEAN, no DRC/LVS, no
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
