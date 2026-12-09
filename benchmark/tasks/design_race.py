"""Race task 3, scripted mode: size the SKY130 5T OTA to its spec at least
power, through Bifrost, virtuoso-bridge-lite and skillbridge.

ROADMAP.md, "The proof: a task race", task 3. The job is the benchmark's
SKY130 5T OTA (benchmark/design/sky130.py: six variables; dc gain at least
40 dB, unity-gain bandwidth at least 50 MHz, phase margin at least 60
degrees; least power), sized by Bayesian optimisation from the designer's
start with a budget of 200 simulations in batches of 4 (the design
benchmark's and benchmark/tasks/missions.py's), for each seed. Every lane runs
the same engine (``bayesopt.BayesOpt``) with the same seed, so every lane
must simulate the same points in the same order and end at the same
proposal; that is checked.

A round is what it is on Virtuoso: an OCEAN script written to the EDA host,
OCEAN started on it in the background, its log read to see that it ended
cleanly, and its results table read. Each lane does those four things with
its own means:

* Bifrost, by hand: the tools an agent calls, in this process, with the
  session's SSH link and SKILL relay on the rig: ``bo_start``, then per round
  ``run_ocean``, ``check_sim_log`` and ``bo_step``. The scripts go up over
  SSH, verified by reading them back; OCEAN is started by ``ag_runOcean``
  over the SKILL relay; the log and table come back over SSH.
* Bifrost, as a mission: ``mission_start`` and ``mission_status`` (which
  waits), the same session. The mission's thread does each round's four
  steps itself, reading the log on its own schedule (mission.py, POLL_*).
* virtuoso-bridge-lite: its own SSH runner (``SSHRunner.upload`` and
  ``download``, OpenSSH with ControlMaster, its default) for the files, and
  ``execute_skill`` through its tunnel and daemon to start OCEAN with
  ``system()``, the command agent.il's ag_runOcean runs.
* skillbridge: it moves no files, so every step is a SKILL call through its
  Workspace: ``benchWrite(path text)`` writes the script, ``system()``
  starts OCEAN, ``benchFile(path)`` reads the log and the table. Each file
  is one call; on Virtuoso it would be a procedure of the agent's own
  (``outfile``, ``fprintf``, ``close``, or ``infile`` and ``gets`` in a
  loop), loaded first. That favours skillbridge.

For the two competitors this harness plays the agent's part the way Bifrost
does it, which also favours them: it writes the same OCEAN script Bifrost
writes (``render_script``), parses the table with Bifrost's parser and
proposes each round with Bifrost's optimiser. An agent on either would
have to write all three itself.

Every lane but the mission is given a perfect wait: it reads the log once,
the moment the round has ended (the harness knows). The mission finds out by
reading the log, on its own schedule, over the link. So the by-hand lanes'
times are a floor no agent reaches.

The EDA host has no Virtuoso and no OCEAN. The stand-in Virtuoso
(benchmark/competitors/standin.py) answers each start as Virtuoso would,
and passes it on to this harness, which plays OCEAN on the EDA host
(``EdaSim``): it reads the script that was written there, runs each of its
runs in ngspice (SKY130, one ngspice per core on the server's cores), writes
the results table the script's ``agRun`` would write and then the log's end
(``AG_OCEAN_DONE``). Its log says only that the runs ran.

Recorded per lane and seed: wall time, rounds, simulations, the time spent
simulating, every step's count and time, polls and how long each round
waited to be read (the mission), the tool calls an agent would make, and
the proposal. Checked after the clock stops: the same points as every
other lane, every script arriving as sent, every read matching the file on
disk, and the proposal re-simulated independently (sky130_compare's check:
the full model library, four times the AC points) meeting the spec. A lane
that fails a check scores nothing; its time is kept.

The tool calls: Bifrost by hand, ``bo_start`` then three a round (at least
two if it never reads a log); the mission, ``mission_start`` and each
``mission_status``; the competitors, four a round if each step is a tool
call. An agent with a Python sandbox could instead write the whole loop as
one script against either competitor's Python API, in a few calls; it would
then have written the optimiser, the OCEAN script and the table parser
itself. No model is in the loop here: turns are counted, not timed.

The rig is benchmark/competitors/bench.py's (benchmark/REPORT.md, section 5):

    export SKY130_PDK=<dir>/sky130A          # see benchmark/design/sky130.py
    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/design_race.py \\
        --vbl <virtuoso-bridge-lite checkout> --skillbridge <skillbridge checkout>
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import pwd
import re
import shutil
import socket
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "server" / "src"))
sys.path.insert(0, str(REPO / "benchmark" / "competitors"))
sys.path.insert(0, str(REPO / "benchmark" / "design"))

import bench  # noqa: E402
import sky130 as sk  # noqa: E402
import sky130_compare as cmp  # noqa: E402

CIRCUIT = "ota_5t"
BUDGET = 200
BATCH = 4
LIB, CELL = "agent_scratch", "ota5t"
BLOCK = f"{LIB}/{CELL}"
BENCH = "ota5t_tb_ideal"            # plan_testbench's name for the ideal bench
PINS = ["VDD", "VSS", "inp", "inn", "out"]
ROLES = {"VDD": {"supply": sk.VDD}, "VSS": {"ground": True},
         "inp": {"input": {"dc": 0.9, "ac": 0.5}},
         "inn": {"input": {"dc": 0.9, "ac": -0.5}},
         "out": {"output": True, "load_cap": 1e-12}}
ANALYSES = {"ac": {"start": 1, "stop": 1e10, "dec": 20}, "dc": {}}
MEASURES = [{"metric": "dc_gain_db", "net": "out"}, {"metric": "ugbw_hz", "net": "out"},
            {"metric": "phase_margin_deg", "net": "out"}, {"metric": "power_w"}]
#: Where the competitors put their files on the EDA host, one directory each.
RACE_DIR = "race"
#: The longest a round may take before a lane is an error.
ROUND_TIMEOUT_S = 300.0
OUT = REPO / "benchmark" / "results" / "design_race.json"

LANES = {
    "bifrost_mission": {"tool": "Bifrost", "way": "as a mission",
                        "how": "mission_start and mission_status; the mission's thread "
                               "writes each script over SSH, starts OCEAN with ag_runOcean "
                               "over the SKILL relay and reads the log and table over SSH"},
    "bifrost_hand": {"tool": "Bifrost", "way": "by hand",
                     "how": "bo_start, then run_ocean, check_sim_log and bo_step a round; "
                            "scripts over SSH (verified), ag_runOcean over the SKILL relay, "
                            "log and table over SSH"},
    "vbl": {"tool": "virtuoso-bridge-lite", "way": "by hand",
            "how": "SSHRunner.upload and download (OpenSSH, ControlMaster) for the files; "
                   "execute_skill through its tunnel and daemon for system()"},
    "skillbridge": {"tool": "skillbridge", "way": "by hand",
                    "how": "every step a SKILL call through its Workspace, over ssh -N -L "
                           "to its Unix socket: benchWrite, system(), benchFile"},
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def shell_start(script: str, log: str) -> str:
    """The SKILL that starts OCEAN in the background: what agent.il's
    ag_runOcean runs, as any bridge can send it."""
    cmd = (f"( ocean -nograph -replay {script} > {log} 2>&1 ; "
           f"echo AG_OCEAN_DONE >> {log} ) &")
    return f'system("{cmd}")'


# -- the EDA host's simulator -------------------------------------------------

AGRUN = re.compile(r'^agRun\( agPort "([^"]+)" "([^"]*)" \)$', re.MULTILINE)
TABLE = re.compile(r'^agTable = simplifyFilename\( "([^"]+)" \)$', re.MULTILINE)
HEADER = re.compile(r'^fprintf\( agPort "AGRES v=1 bench=%s%s\\n" "([^"]*)" "([^"]*)" \)$',
                   re.MULTILINE)
MEASURE = re.compile(r'^  list\("(\w+)" ', re.MULTILINE)


class EdaSim:
    """OCEAN on the EDA host, played by the harness.

    The stand-in Virtuoso sends each start here (a UDP datagram, script and
    log). For each: the script is read from the EDA host's disk, the log's
    first line written at once, each run simulated in ngspice (one per
    core), the table written as the script's agRun would, then the log
    ended with AG_OCEAN_DONE twice (the script's printf, the shell's echo).
    Files are written whole and renamed into place, owned by the EDA
    account, so a read sees the old file or the new one, never half."""

    def __init__(self, cores: list[int], pdk: Path, user: str) -> None:
        self.sim = cmp.Simulator(cores)
        self.circuit = sk.CIRCUITS[CIRCUIT]
        self.include = sk.slim_include(pdk)
        account = pwd.getpwnam(user)
        self.uid, self.gid = account.pw_uid, account.pw_gid
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.lock = threading.Lock()
        self.rounds: list[dict] = []
        self.by_script: dict[str, dict] = {}
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                data, _ = self.sock.recvfrom(65536)
            except OSError:
                return
            try:
                script, log = data.decode().split("\t")
            except ValueError:
                continue
            entry = self._entry(script)
            entry.update(log=log, received=time.monotonic())
            threading.Thread(target=self._play, args=(entry,), daemon=True).start()

    def _entry(self, script: str) -> dict:
        with self.lock:
            entry = self.by_script.get(script)
            if entry is None or "received" in entry:
                entry = {"script": script, "done": threading.Event()}
                self.by_script[script] = entry
                self.rounds.append(entry)
            return entry

    def expect(self, script: str) -> dict:
        """A start about to be sent: what the lane waits on."""
        return self._entry(script)

    def _write(self, path: str, data: bytes) -> None:
        tmp = Path(f"{path}.sim{threading.get_ident()}")
        tmp.write_bytes(data)
        os.chown(tmp, self.uid, self.gid)
        tmp.chmod(0o644)
        os.replace(tmp, path)

    def _play(self, entry: dict) -> None:
        try:
            text = Path(entry["script"]).read_bytes()
            entry["script_sha"] = sha(text)
            body = text.decode("ascii")
            banner = (f"OCEAN (the benchmark's simulator): replaying {entry['script']}\n"
                      .encode())
            self._write(entry["log"], banner)
            runs = AGRUN.findall(body)
            table = TABLE.search(body).group(1)
            head = HEADER.search(body)
            names = MEASURE.findall(body)
            entry.update(table=table, points=[tags for _, tags in runs])
            values = []
            for _, tags in runs:
                pairs = dict(item.split("=", 1) for item in tags.split())
                values.append({k: float(pairs[k]) for k in self.circuit["variables"]})
            t0 = time.monotonic()
            outs = self.sim.run(self.circuit, values, self.include)
            entry["sim_s"] = time.monotonic() - t0
            lines = [f"AGRES v=1 bench={head.group(1)}{head.group(2)}"]
            for (label, tags), (metrics, _) in zip(runs, outs):
                row = f"ROW run={label} {tags}"
                if metrics is None:
                    lines.append(row + " status=error")
                    continue
                parts = [row, "status=ok"]
                for name in names:
                    parts.append(f"{name}={self._metric(name, metrics)}")
                lines.append(" ".join(parts))
            lines.append(f"AGEND rows={len(runs)}")
            table_bytes = ("\n".join(lines) + "\n").encode()
            entry["table_sha"] = sha(table_bytes)
            self._write(table, table_bytes)
            log = banner + f"{len(runs)} runs\nAG_OCEAN_DONE\nAG_OCEAN_DONE\n".encode()
            entry["log_sha"] = sha(log)
            self._write(entry["log"], log)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            entry["finished"] = time.monotonic()
            entry["done"].set()

    @staticmethod
    def _metric(name: str, metrics: dict) -> str:
        """A measure as agMeasure prints it: %.6g, or nan."""
        if name == "i_VS_VDD":
            x = metrics.get("power_w")
            x = None if x is None else x / sk.VDD
        else:
            x = metrics.get(name)
        return "nan" if x is None else f"{x:.6g}"

    def take(self) -> list[dict]:
        """Every round since the last take, in the order they were started."""
        with self.lock:
            out, self.rounds = self.rounds, []
            self.by_script = {}
        return out

    def close(self) -> None:
        self.sock.close()


# -- Bifrost's session on the rig ---------------------------------------------

class Instrument:
    """Each channel step Bifrost's session takes, counted and timed: an SSH
    write or read (SshLink.put_file, read_file) and a SKILL call over the
    relay that starts OCEAN (SkillApi.run_ocean). Each read keeps the bytes'
    digest, checked against the file on disk after the clock stops."""

    def __init__(self, link, skill) -> None:
        self.steps: list[dict] = []
        self.wrapped: list[tuple] = []
        self._wrap(link, "put_file", lambda a, out: {"path": a[1], "sent_sha": sha(a[0]),
                                                     "verified": bool(out.get("verified"))})
        self._wrap(link, "read_file", lambda a, out: {"path": a[0], "sha": sha(out)})
        self._wrap(skill, "run_ocean", lambda a, out: {"path": a[0], "ok": bool(out.ok)})

    def _wrap(self, obj, name: str, describe) -> None:
        inner = getattr(obj, name)
        self.wrapped.append((obj, name, name in vars(obj), inner))

        def step(*a, **k):
            t0 = time.perf_counter()
            out = inner(*a, **k)
            took = time.perf_counter() - t0
            self.steps.append({"op": name, "at": time.monotonic(), "s": took,
                               **describe(a, out)})
            return out
        setattr(obj, name, step)

    def take(self) -> list[dict]:
        out, self.steps = self.steps, []
        return out

    def undo(self) -> None:
        for obj, name, own, inner in reversed(self.wrapped):
            if own:
                setattr(obj, name, inner)
            else:
                delattr(obj, name)
        self.wrapped = []


def wire(srv, tool, setup, work: Path) -> Instrument:
    """Point the server's session at the rig: the SSH link and SKILL relay
    the tool opened, a journal of its own, nothing typed (the rig has no
    screen: a fall back to typing raises)."""
    from bifrost_mcp import sshlink
    from bifrost_mcp import transport as transport_mod
    from bifrost_mcp.journal import Journal
    s = srv.SESSION
    journal = Journal(work / f"session_{int(time.time() * 1000)}.jsonl")
    s.journal = journal
    s.ciw.journal = journal
    s.cfg.remote.home = setup.bifrost
    s.ssh = tool.link
    stack = transport_mod.Stack()
    stack.replace(transport_mod.Probe("vnc", True, frozenset(transport_mod.CAPABILITIES),
                                      rank=90, note="the rig has no screen"))
    stack.replace(sshlink.probe_from(tool.link.target, reachable=True,
                                     how=getattr(tool.link, "_how", "paramiko")))
    s.transports = stack
    s.relay = tool.relay
    s.ciw.relay = tool.relay
    s.ciw.link = bench.NoScreen()
    return Instrument(tool.link, s.skill)


def prepare(srv) -> dict:
    """The bench planned and the block cleared through block_alone, as an
    agent would have done before sizing (untimed), and the parts of the
    sizing every lane writes its scripts from."""
    from bifrost_mcp.journal import Journal
    s = srv.SESSION
    s.journal = Journal(Path(tempfile.mkdtemp(prefix="race_")) / "prepare.jsonl")
    s.benches, s.bayes, s.missions = {}, {}, {}
    out = srv.plan_testbench(LIB, CELL, ROLES, pins=PINS)
    if BENCH not in s.benches:
        raise RuntimeError(f"plan_testbench did not plan {BENCH}: {out[:300]}")
    clear_tiers(srv)
    circuit = sk.CIRCUITS[CIRCUIT]
    entry = srv._learning_setup("race", BENCH, ANALYSES, MEASURES, circuit["spec"], BLOCK,
                                [circuit["objective"]["metric"]], list(circuit["variables"]),
                                "Bayesian sizing")
    if isinstance(entry, str):
        raise RuntimeError(entry)
    return entry


def clear_tiers(srv) -> None:
    from bifrost_mcp import tiers
    for tier, check in (("checks", "review"), ("operating_point", "operating_point"),
                        ("block_alone", "nominal")):
        tiers.record(srv.SESSION.journal, tiers.make_result(BLOCK, tier, check, "pass"))


def make_bo(seed: int):
    """The engine bo_start builds for these arguments."""
    from bifrost_mcp import bayesopt, optimiser
    circuit = sk.CIRCUITS[CIRCUIT]
    return bayesopt.BayesOpt(name=f"s{seed}", bench=BENCH,
                             variables=optimiser.make_variables(circuit["variables"]),
                             spec=dict(circuit["spec"]),
                             objective=optimiser.vet_objective(circuit["objective"]),
                             max_sims=BUDGET, batch=BATCH, seed=seed)


# -- the lanes ----------------------------------------------------------------

def bifrost_hand(srv, eda: EdaSim, inst: Instrument, seed: int) -> dict:
    circuit = sk.CIRCUITS[CIRCUIT]
    name = f"hand{seed}"
    calls: dict[str, list[float]] = {"bo_start": [], "run_ocean": [], "check_sim_log": [],
                                     "bo_step": []}

    def tool(key, fn, *a, **k):
        t0 = time.perf_counter()
        out = fn(*a, **k)
        calls[key].append(time.perf_counter() - t0)
        if out.startswith("["):
            raise RuntimeError(f"{key}: {out[:300]}")
        return json.loads(out)

    started = time.monotonic()
    out = tool("bo_start", srv.bo_start, name, BENCH, ANALYSES, MEASURES,
               circuit["variables"], circuit["spec"], BLOCK, circuit["objective"],
               max_sims=BUDGET, batch=BATCH, seed=seed)
    rounds = 0
    while "script" in out:
        rounds += 1
        script = out["script"]
        log = script[:-len(".ocn")] + ".log"
        waiting = eda.expect(script)
        tool("run_ocean", srv.run_ocean, script, log, confirm=True)
        if not waiting["done"].wait(ROUND_TIMEOUT_S):
            raise RuntimeError(f"round {rounds} did not end")
        health = tool("check_sim_log", srv.check_sim_log, log)
        if not health.get("usable"):
            raise RuntimeError(f"round {rounds}: {health}")
        out = tool("bo_step", srv.bo_step, name)
    wall = time.monotonic() - started
    return {"wall_s": wall, "rounds": rounds, "best": out.get("best"),
            "meets_spec": bool(out.get("meets_spec")), "stopped": out.get("stopped"),
            "tool_calls": sum(map(len, calls.values())),
            "tool_calls_least": 1 + 2 * rounds,
            "tools": {k: {"n": len(v), "s": round(sum(v), 4)} for k, v in calls.items()},
            "steps": inst.take()}


def bifrost_mission(srv, eda: EdaSim, inst: Instrument, seed: int) -> dict:
    circuit = sk.CIRCUITS[CIRCUIT]
    name = f"mission{seed}"
    calls: dict[str, list[float]] = {"mission_start": [], "mission_status": []}
    started = time.monotonic()
    t0 = time.perf_counter()
    out = srv.mission_start(name, BENCH, ANALYSES, MEASURES, circuit["variables"],
                            circuit["spec"], BLOCK, circuit["objective"], method="bayes",
                            budget={"sims": BUDGET}, batch=BATCH, seed=seed, confirm=True)
    calls["mission_start"].append(time.perf_counter() - t0)
    if out.startswith("["):
        raise RuntimeError(f"mission_start: {out[:300]}")
    while True:
        t0 = time.perf_counter()
        st = json.loads(asyncio.run(srv.mission_status(name, wait_s=600, events=0)))
        calls["mission_status"].append(time.perf_counter() - t0)
        if st["state"] != "running":
            break
    wall = time.monotonic() - started
    if st["state"] != "done" or st.get("outcome") != "proposal":
        raise RuntimeError(f"the mission ended {st['state']}, {st.get('outcome')}: "
                           f"{st.get('reason')}")
    result = st.get("result") or {}
    return {"wall_s": wall, "rounds": st["spent"]["rounds"], "best": result.get("best"),
            "meets_spec": bool(result.get("meets_spec")), "stopped": st.get("reason"),
            "tool_calls": sum(map(len, calls.values())), "tool_calls_least": 2,
            "tools": {k: {"n": len(v), "s": round(sum(v), 4)} for k, v in calls.items()},
            "steps": inst.take()}


class VblFiles:
    """virtuoso-bridge-lite's own means: its SSH runner for files,
    execute_skill for SKILL."""

    def __init__(self, tool: bench.VblSkill, work: Path) -> None:
        self.tool, self.work = tool, work

    def write(self, path: str, data: bytes) -> None:
        local = self.work / "vbl_script.ocn"
        local.write_bytes(data)
        r = self.tool.runner.upload(local, path)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])

    def start(self, script: str, log: str) -> None:
        self.tool.call(shell_start(script, log))

    def read(self, path: str) -> bytes:
        local = self.work / "vbl_read.txt"
        local.unlink(missing_ok=True)
        r = self.tool.runner.download(path, local)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])
        return local.read_bytes()


class SkillbridgeFiles:
    """skillbridge's only means: SKILL calls through its Workspace."""

    def __init__(self, tool: bench.SkillbridgeSkill) -> None:
        self.tool = tool

    def write(self, path: str, data: bytes) -> None:
        if self.tool.ws["benchWrite"](path, data.decode("ascii")) is not True:
            raise RuntimeError("benchWrite did not answer t")

    def start(self, script: str, log: str) -> None:
        cmd = shell_start(script, log)[len('system("'):-len('")')]
        if self.tool.ws["system"](cmd) is not True:
            raise RuntimeError("system() did not answer t")

    def read(self, path: str) -> bytes:
        return self.tool.ws["benchFile"](path).encode("ascii")


def by_steps(files, entry: dict, eda: EdaSim, base: str, seed: int) -> dict:
    """A competitor's lane: each round's four steps through its own means;
    the agent's part (the script, the parse, the next points) done as
    Bifrost does it, untimed apart from being inside the wall time."""
    from bifrost_mcp.ocean import Run, parse_table, render_script
    from bifrost_mcp.simcheck import check_log
    bo = make_bo(seed)
    bench_ = entry["bench"]
    ops: dict[str, list[float]] = {"write": [], "start": [], "read_log": [], "read_table": []}
    reads: list[dict] = []
    sent: list[dict] = []

    def step(key, fn, *a):
        t0 = time.perf_counter()
        out = fn(*a)
        ops[key].append(time.perf_counter() - t0)
        return out

    started = time.monotonic()
    rounds = 0
    while True:
        cands = bo.next_batch()
        if not cands:
            break
        rounds += 1
        label = f"s{seed}_r{rounds}"
        script, log, table = (f"{base}/{label}.ocn", f"{base}/{label}.log",
                              f"{base}/{label}.txt")
        runs = [Run(c.label, temp=None, model_files=[],
                    desvars={**bench_.supply_variables, **c.values},
                    fixed=bench_.fixed_variables) for c in cands]
        text = render_script(lib=bench_.lib, cell=bench_.cell, analyses=entry["analyses"],
                             measures=entry["built"], runs=runs,
                             results_dir=f"{base}/{label}", table_path=table,
                             saves=entry["saves"], supplies=entry["supplies"],
                             title=f"race, seed {seed}, round {rounds}").encode("ascii")
        step("write", files.write, script, text)
        sent.append({"path": script, "sent_sha": sha(text)})
        waiting = eda.expect(script)
        step("start", files.start, script, log)
        if not waiting["done"].wait(ROUND_TIMEOUT_S):
            raise RuntimeError(f"round {rounds} did not end")
        got = step("read_log", files.read, log)
        reads.append({"path": log, "sha": sha(got)})
        if not check_log(got.decode()).usable:
            raise RuntimeError(f"round {rounds}: the log is not usable")
        got = step("read_table", files.read, table)
        reads.append({"path": table, "sha": sha(got)})
        bo.take(parse_table(got.decode(), entry["built"]))
    wall = time.monotonic() - started
    best = bo.best
    return {"wall_s": wall, "rounds": rounds, "best": best.as_dict() if best else None,
            "meets_spec": bool(bo.result().get("meets_spec")), "stopped": bo.reason,
            "tool_calls": 4 * rounds, "tool_calls_least": 4 * rounds,
            "ops": {k: {"n": len(v), "s": round(sum(v), 4),
                        "median_ms": round(1000 * statistics.median(v), 2) if v else None}
                    for k, v in ops.items()},
            "reads": reads, "sent": sent}


# -- checks after the clock stops ---------------------------------------------

def bifrost_ops(steps: list[dict]) -> dict:
    """Bifrost's channel steps by kind: script writes, starts, log reads
    (the mission's polls) and table reads."""
    kinds = {"write": [], "start": [], "read_log": [], "read_table": []}
    for s in steps:
        if s["op"] == "put_file":
            kinds["write"].append(s["s"])
        elif s["op"] == "run_ocean":
            kinds["start"].append(s["s"])
        elif s["path"].endswith(".log"):
            kinds["read_log"].append(s["s"])
        else:
            kinds["read_table"].append(s["s"])
    return {k: {"n": len(v), "s": round(sum(v), 4),
                "median_ms": round(1000 * statistics.median(v), 2) if v else None}
            for k, v in kinds.items()}


def checks(out: dict, rounds: list[dict], reference_points: list | None) -> dict:
    """What the lane did, against what the simulator saw."""
    done = {r["script"]: r for r in rounds}
    written = {}
    for r in rounds:
        if "log" in r:
            written[r["log"]] = r.get("log_sha")
        if "table" in r:
            written[r["table"]] = r.get("table_sha")
    reads = out.get("reads") or [s for s in out.get("steps", []) if s["op"] == "read_file"]
    sent = out.get("sent") or [s for s in out.get("steps", []) if s["op"] == "put_file"]
    # A poll may read the log before the round ends: only the last read of
    # each log must be the finished log; every table read must match.
    last = {}
    for r in reads:
        last[r["path"]] = r["sha"]
    reads_ok = all(sha_ == written.get(path) for path, sha_ in last.items())
    scripts_ok = all(done.get(s["path"], {}).get("script_sha") == s["sent_sha"]
                     and s.get("verified", True) for s in sent)
    points = [p for r in rounds for p in r.get("points", [])]
    errors = [r["error"] for r in rounds if r.get("error")]
    return {"points": points,
            "same_points": reference_points is None or points == reference_points,
            "scripts_arrived_as_sent": scripts_ok,
            "reads_match_disk": reads_ok,
            "simulator_errors": errors,
            "sim_s": round(sum(r.get("sim_s", 0.0) for r in rounds), 3),
            "simulations": len(points)}


def waiting(steps: list[dict], rounds: list[dict]) -> list[float]:
    """How long each round waited, from its table being written to the
    mission reading it."""
    out = []
    for r in rounds:
        reads = [s["at"] for s in steps if s["op"] == "read_file"
                 and s["path"] == r.get("table")]
        if reads and "finished" in r:
            out.append(round(min(reads) - r["finished"], 4))
    return out


def run_lane(key: str, lane, srv, eda: EdaSim, inst, entry, setup, seed: int,
             reference: dict) -> dict:
    base = f"/home/{setup.args.user}/{RACE_DIR}/{key}"
    setup.ssh(f"rm -rf {base} {setup.bifrost}/sim && mkdir -p {base} "
              f"{setup.bifrost}/sim/{BENCH}")
    eda.take()
    if inst is not None:
        inst.take()
    error = None
    try:
        if key == "bifrost_hand":
            out = bifrost_hand(srv, eda, inst, seed)
        elif key == "bifrost_mission":
            out = bifrost_mission(srv, eda, inst, seed)
        else:
            out = by_steps(lane, entry, eda, base, seed)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        out = {"wall_s": None, "steps": inst.take() if inst else []}
    rounds = eda.take()
    for r in rounds:                       # a start still running: let it end
        if "received" in r:
            r["done"].wait(ROUND_TIMEOUT_S)
    # A start the simulator never heard of is an error of the lane's.
    lost = [r["script"] for r in rounds if "received" not in r]
    if lost and error is None:
        error = f"OCEAN was never started for {lost[0]}"
    row = {"lane": key, "seed": seed, "error": error,
           **{k: v for k, v in out.items() if k not in ("steps", "reads", "sent")}}
    if "steps" in out:
        row["ops"] = bifrost_ops(out["steps"])
    if key == "bifrost_mission" and "steps" in out:
        row["polls"] = row["ops"]["read_log"]["n"]
        row["waited_s"] = waiting(out["steps"], rounds)
    check = checks(out, rounds, reference.get(seed))
    if error is None and check["points"]:
        reference.setdefault(seed, check["points"])
    row["check"] = {k: v for k, v in check.items() if k != "points"}
    row["simulations"] = check["simulations"]
    row["sim_s"] = check["sim_s"]
    row["right"] = (error is None and check["same_points"] and check["scripts_arrived_as_sent"]
                    and check["reads_match_disk"] and not check["simulator_errors"]
                    and bool(row.get("meets_spec")))
    return row


def proposals_check(rows: list[dict], pdk: Path, cores: list[int]) -> dict:
    """Each seed's proposal re-simulated independently (sky130_compare's
    check), once per distinct proposal."""
    circuit = sk.CIRCUITS[CIRCUIT]
    sim = cmp.Simulator(cores)
    seen: dict[str, dict] = {}
    for r in rows:
        best = r.get("best")
        if not best:
            continue
        key = json.dumps(best["values"], sort_keys=True)
        if key not in seen:
            seen[key] = {"values": best["values"], "metrics": best.get("metrics") or {}}
    out = {}
    designs = list(seen.values())
    for d, c in zip(designs, cmp.check(circuit, designs, sim, pdk)):
        out[json.dumps(d["values"], sort_keys=True)] = c
    for r in rows:
        best = r.get("best")
        c = out.get(json.dumps(best["values"], sort_keys=True)) if best else None
        r["meets_on_check"] = bool(c and c.get("meets_on_check"))
        r["right"] = r["right"] and r["meets_on_check"]
    return {k: {"meets_on_check": v.get("meets_on_check"), "metrics": v.get("metrics")}
            for k, v in out.items()}


def reference_power() -> float | None:
    path = REPO / "benchmark" / "results" / "design_sky130.json"
    try:
        data = json.loads(path.read_text())
    except OSError:
        return None
    for c in data.get("circuits", []):
        if c.get("circuit") == CIRCUIT:
            return c["reference"]["value"]
    return None


def summary(rows: list[dict], ref_power: float | None) -> list[dict]:
    out = []
    for rtt in sorted({r["rtt_ms"] for r in rows}):
        for key in LANES:
            mine = [r for r in rows if r["rtt_ms"] == rtt and r["lane"] == key]
            good = [r for r in mine if r["wall_s"] is not None]
            if not mine:
                continue

            def med(f, good=good):
                # Six significant figures: rounding to places of a unit made
                # a power of 1.03e-4 W read 1e-4, and its gap -2.7% for +0.7%.
                vals = [f(r) for r in good]
                vals = [v for v in vals if v is not None]
                return float(f"{statistics.median(vals):.6g}") if vals else None

            def bridge(r):
                return sum(v["s"] for v in (r.get("ops") or {}).values())

            power = med(lambda r: (r.get("best") or {}).get("metrics", {}).get("power_w"))
            out.append({
                "rtt_ms": rtt, "lane": key, "n": len(mine),
                "right": sum(r["right"] for r in mine),
                "wall_s": med(lambda r: r["wall_s"]),
                "sim_s": med(lambda r: r["sim_s"]),
                "bridge_s": med(bridge),
                "rounds": med(lambda r: r["rounds"]),
                "simulations": med(lambda r: r["simulations"]),
                "tool_calls": med(lambda r: r["tool_calls"]),
                "tool_calls_least": med(lambda r: r["tool_calls_least"]),
                "steps": med(lambda r: sum(v["n"] for v in (r.get("ops") or {}).values())),
                "polls": med(lambda r: r.get("polls")),
                "waited_s": med(lambda r: sum(r["waited_s"]) if "waited_s" in r else None),
                "power_w": power,
                "gap_to_reference_pct": (None if power is None or not ref_power else
                                         round(100 * (power - ref_power) / ref_power, 2)),
            })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--server-cores", default="2,3",
                    help="cores for the SSH server, the delay proxy and the simulator")
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--lanes", default=",".join(LANES))
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401
    from bifrost_mcp import mission
    from bifrost_mcp import server as srv

    # Importing the server sets up FastMCP's logging: a rich handler on the
    # root logger, which then formats every debug line a client logs (vbl
    # logs each call) inside the timed part. The race (race.py) never
    # imports the server, so it has none; nor has this, from here on.
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(logging.WARNING)

    # What ran is what was imported: read before the race, so an edit made
    # while it runs does not mark the run as made with uncommitted changes.
    versions = bench.tool_versions(args)
    pdk = sk.pdk_dir()
    keys = [k for k in args.lanes.split(",") if k]
    entry = prepare(srv)
    work = Path(tempfile.mkdtemp(prefix="bench_design_race_"))
    rows, conditions, reference = [], [], {}
    try:
        with bench.rig(args, work) as (setup, token, cores):
            eda = EdaSim(cores or [0, 1], pdk, args.user)
            setup.ssh(f"echo {eda.port} > ~/bench/ocean_port")
            try:
                for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
                    with bench.delayed(setup, args, cores, rtt) as condition:
                        conditions.append(condition)
                        rows += race(args, setup, token, srv, eda, entry, keys, rtt,
                                     reference, work)
            finally:
                eda.close()
                setup.ssh(f"rm -rf ~/{RACE_DIR} {setup.bifrost}/sim; true")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    # Untimed, on every core: each distinct proposal re-simulated.
    proposals = proposals_check(rows, pdk, sorted(set(cores) | {0, 1}))

    ref_power = reference_power()
    out = {
        "what": __doc__.split("\n\n")[0].replace("\n", " "),
        "environment": {**bench.environment(args, cores),
                        "simulator": "ngspice, SKY130 (slim model library in the loop), "
                                     f"one per core on cores {cores or [0, 1]}, played "
                                     "by the harness for every start the stand-in passes "
                                     "on (EdaSim)"},
        "tools": versions,
        "config": {"circuit": CIRCUIT, "budget": BUDGET, "batch": BATCH,
                   "seeds": args.seeds, "spec": sk.CIRCUITS[CIRCUIT]["spec"],
                   "objective": sk.CIRCUITS[CIRCUIT]["objective"],
                   "reference_power_w": ref_power,
                   **{k.lower(): v for k, v in vars(mission).items()
                      if k.startswith("POLL_")}},
        "lanes": {k: LANES[k] for k in keys},
        "conditions": conditions,
        "summary": summary(rows, ref_power),
        "proposals": proposals,
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    for s in out["summary"]:
        print(json.dumps(s))
    print(f"wrote {args.out}")


def race(args, setup, token, srv, eda: EdaSim, entry: dict, keys: list[str], rtt: int,
         reference: dict, work: Path) -> list[dict]:
    """Every seed through every lane at one round trip, the lanes' order
    turned each seed so drift falls on all of them alike."""
    tools = {}
    rows = []
    inst = None
    try:
        if {"bifrost_hand", "bifrost_mission"} & set(keys):
            tools["bifrost"] = bench.BifrostSkill(setup, "paramiko")
        if "vbl" in keys:
            tools["vbl"] = bench.VblSkill(setup, token)
        if "skillbridge" in keys:
            tools["skillbridge"] = bench.SkillbridgeSkill(setup, False)
        for tool in tools.values():
            tool.open()
            tool.call("plus(1 1)")          # warm, as the race does
        if "bifrost" in tools:
            inst = wire(srv, tools["bifrost"], setup, work)
            clear_tiers(srv)
        lanes = {"vbl": VblFiles(tools["vbl"], work) if "vbl" in tools else None,
                 "skillbridge": (SkillbridgeFiles(tools["skillbridge"])
                                 if "skillbridge" in tools else None)}
        for seed in range(args.seeds):
            turn = seed % len(keys)
            for key in keys[turn:] + keys[:turn]:
                row = run_lane(key, lanes.get(key), srv, eda,
                               inst if key.startswith("bifrost") else None, entry, setup,
                               seed, reference)
                row["rtt_ms"] = rtt
                rows.append(row)
                print(f"  +{rtt} ms seed {seed} {key}: "
                      f"{format(row['wall_s'], '.2f') + ' s' if row['wall_s'] else 'error'}, "
                      f"{row.get('rounds')} rounds, {row['simulations']} sims, "
                      f"right {row['right']}" + (f" ({row['error']})" if row["error"] else ""),
                      flush=True)
    finally:
        if inst is not None:
            inst.undo()
        for tool in tools.values():
            tool.close()
    return rows


if __name__ == "__main__":
    main()
