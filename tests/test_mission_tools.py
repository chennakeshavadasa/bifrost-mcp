"""The mission tools: a sizing job the server runs by itself, on a fake box.

The box is a dict of files. Starting OCEAN on a script simulates it at once:
every run in the script is answered from the smooth plant of the optimiser's
tests, the table is written where the script says, and the log ends in
AG_OCEAN_DONE, so each round reads back exactly as a real one would.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest

from bifrost_mcp.ciw import SkillResult
from test_optimiser import AC, MEASURES, ROLES, VARS, plant

SPEC = {"dc_gain_db": {"min": 50}, "ugbw_hz": {"min": 50e6}}
#: The plant's gain tops out near 54 dB inside VARS: never met.
IMPOSSIBLE = {"dc_gain_db": {"min": 60}, "ugbw_hz": {"min": 50e6}}
CORNERS = {"processes": {"tt": [["/pdk/models.scs", "tt"]],
                         "ss": [["/pdk/models.scs", "ss"]]}, "temps": [27]}
BLOCK = "agent_scratch/ota"

RUN_RE = re.compile(r'agRun\( agPort "([^"]+)" "([^"]*)" \)')
TABLE_RE = re.compile(r'agTable = simplifyFilename\( "([^"]+)" \)')
HEADER_RE = re.compile(r'"AGRES v=1 bench=%s%s\\n" "([^"]+)" "([^"]*)"')


class Box:
    """Files on the far machine, and a simulator that answers at once."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.started: list[str] = []
        #: The bandwidth at each process corner, as a share of the plant's.
        self.corner = {"tt": 1.0, "ss": 1.0}
        self.log_text = "simulating\n"
        #: From this script on (1 is the first), every log reports trouble.
        self.trouble_from = 0
        self.finish = True

    def put(self, data: bytes, path: str, **_) -> dict:
        self.files[path] = data.decode()
        return {"verified": True, "transport": "fake"}

    def read(self, path: str, **_) -> SimpleNamespace:
        if path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(text=self.files[path], transport="fake")

    def run_ocean(self, script: str, log: str | None = None, *, confirm: bool = False):
        self.started.append(script)
        text = self.files[script]
        bench, tags = HEADER_RE.search(text).groups()
        lines = [f"AGRES v=1 bench={bench}{tags}"]
        for label, tag_text in RUN_RE.findall(text):
            values = dict(kv.split("=") for kv in tag_text.split())
            p = plant(float(values["w_in"]), float(values["l_in"]))
            ugbw = p["ugbw_hz"] * self.corner[values.get("process", "tt")]
            lines.append(f"ROW run={label} {tag_text} status=ok "
                         f"dc_gain_db={p['gain_db']:.9g} ugbw_hz={ugbw:.9g}")
        lines.append(f"AGEND rows={len(lines) - 1}")
        self.files[TABLE_RE.search(text).group(1)] = "\n".join(lines) + "\n"
        log = log or script[:-4] + ".log"
        trouble = 0 < self.trouble_from <= len(self.started)
        self.files[log] = (self.log_text
                           + ("ERROR: no convergence in transient\n" if trouble else "")
                           + ("AG_OCEAN_DONE\n" if self.finish else ""))
        return SkillResult("t", "OK", lines=[f"OCEAN started, log {log}"])


@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp import tiers
    from bifrost_mcp.journal import Journal

    journal = Journal(tmp_path / "j.jsonl")
    for attr, value in (("journal", journal), ("benches", {}), ("surrogates", {}),
                        ("bayes", {}), ("missions", {})):
        monkeypatch.setattr(srv.SESSION, attr, value)
    box = Box()
    monkeypatch.setattr(srv.SESSION, "put_remote", box.put)
    monkeypatch.setattr(srv.SESSION, "read_remote", box.read)
    monkeypatch.setattr(srv.SESSION.terminal, "upload", box.put)
    monkeypatch.setattr(srv.SESSION.skill, "run_ocean", box.run_ocean)
    srv.plan_testbench("agent_scratch", "ota", ROLES,
                       pins=["VDD", "VSS", "inp", "inn", "out", "ibias"])
    srv.box = box
    srv.clear = lambda: [tiers.record(journal, tiers.make_result(
        BLOCK, tier, check, "pass")) for tier, check in (
        ("checks", "review"), ("operating_point", "operating_point"),
        ("block_alone", "nominal"))]
    yield srv
    for m in list(srv.SESSION.missions.values()):
        m.stop()
        m.wait(10)


def start(server, name="m1", **kw) -> str:
    args = {"name": name, "bench_cell": "ota_tb_ideal", "analyses": AC,
            "measures": MEASURES, "variables": VARS, "spec": SPEC, "block": BLOCK,
            "budget": {"sims": 24}, "confirm": True}
    args.update(kw)
    return server.mission_start(**args)


def wait(server, name="m1", wait_s=60.0) -> dict:
    return json.loads(asyncio.run(server.mission_status(name, wait_s=wait_s)))


def until(condition, timeout=10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


# --------------------------------------------------------------- the loop
def test_two_calls_give_the_proposal_the_rounds_by_hand_give(server) -> None:
    """The mission's proposal is the one bo_start, run_ocean, check_sim_log and
    bo_step give by hand with the same seed: the calls are what changes."""
    server.clear()
    first = json.loads(start(server))
    assert first["state"] in ("running", "done") and "mission_status" in first["next"] \
        or first["state"] == "done"
    final = wait(server)
    assert final["state"] == "done" and final["outcome"] == "proposal"
    assert final["best_so_far"]["meets_spec"] and "proposal, not a change" in final["next"]
    rounds = final["spent"]["rounds"]
    assert len(server.box.started) == rounds         # one script per round, run once

    calls = 1
    out = json.loads(server.bo_start("b1", "ota_tb_ideal", AC, MEASURES, VARS, SPEC,
                                     BLOCK, max_sims=24))
    while "script" in out:
        server.run_ocean(out["script"], confirm=True)
        server.check_sim_log(out["script"][:-4] + ".log")
        out = json.loads(server.bo_step("b1"))
        calls += 3
    assert out["done"] and calls == 1 + 3 * rounds
    assert out["best"]["values"] == final["result"]["best"]["values"]
    assert out["simulations"] == final["spent"]["sims"] <= 24


def test_a_mission_is_journalled_and_teaches_the_bench_model(server) -> None:
    server.clear()
    start(server)
    final = wait(server)
    kinds = [json.loads(line) for line in server.SESSION.journal.tail(2000)]
    events = [k["event"] for k in kinds if k.get("kind") == "mission_event"]
    assert events[0] == "started" and events[-1] == "done"
    assert events.count("round") == events.count("round_done") == final["spent"]["rounds"]
    assert any(k.get("kind") == "mission_start" and k["budget"]["sims"] == 24 for k in kinds)
    fit = json.loads(server.surrogate_fit("ota_tb_ideal"))
    assert fit["rows"] == final["spent"]["sims"]


def test_the_last_rounds_files_carry_a_tag_of_their_launch(server) -> None:
    """A log the last mission of this name left, ending in AG_OCEAN_DONE, is
    never read as this one's: the names differ."""
    server.clear()
    start(server)
    wait(server)
    before = set(server.box.started)
    out = json.loads(start(server))
    final = wait(server)
    assert not before & set(server.box.started[len(before):])
    files = final["last_round_files"]
    assert files["log"].endswith(".log") and files["label"] in files["log"]
    assert out["name"] == "m1"


# ---------------------------------------------------------------- fences
def test_the_fences_of_the_learning_tools_hold(server) -> None:
    out = start(server)
    assert out.startswith("[refused]") and "block-alone" in out
    server.clear()
    assert start(server, spec={"psrr_db": {"min": 60}}).startswith(
        "[bad_input] not measured")
    assert start(server, name="two words").startswith("[bad_input]")
    for bad in ({"sims": 2}, {"sims": 10.5}, {"minutes": 0}, {"runs": 9}):
        assert start(server, budget=bad).startswith("[bad_input]"), bad
    assert start(server, method="genetic").startswith("[bad_input]")
    assert start(server, licence_wait_minutes=0).startswith("[bad_input]")
    assert start(server, corners={"temps": [27]}).startswith("[bad_input] corners")
    assert start(server, corners={**CORNERS, "colour": 1}).startswith(
        "[bad_input] corners")
    assert server.box.started == [] and server.SESSION.missions == {}


def test_confirm_and_dry_run(server, monkeypatch) -> None:
    server.clear()
    monkeypatch.setattr(server.SESSION.cfg.safety, "confirm_writes", True)
    out = start(server, confirm=False)
    assert out.startswith("[policy]") and "confirm=true" in out
    monkeypatch.setattr(server.SESSION.cfg.safety, "dry_run", True)
    assert start(server).startswith("[refused] dry run")
    assert server.box.started == [] and server.SESSION.missions == {}


def test_a_running_name_is_not_taken_twice(server) -> None:
    server.clear()
    server.box.finish = False                # the first round never ends
    start(server)
    until(lambda: server.box.started)
    assert start(server).startswith("[refused] mission m1 is running")
    json.loads(server.mission_stop("m1"))
    assert server.SESSION.missions["m1"].wait(10)
    server.box.finish = True
    assert json.loads(start(server))["name"] == "m1"     # ended: free again


# ----------------------------------------------------------- checkpoints
def test_a_spent_budget_waits_for_the_designer(server) -> None:
    server.clear()
    start(server, spec=IMPOSSIBLE, budget={"sims": 8})
    st = wait(server)
    assert st["state"] == "checkpoint" and st["question"]["why"] == "budget"
    assert "mission_continue" in st["next"] and not st["best_so_far"]["meets_spec"]
    ran = len(server.box.started)
    assert server.mission_continue("m1", confirm=True).startswith("[bad_input] still spent")
    json.loads(server.mission_continue("m1", more_sims=8, confirm=True))
    st = wait(server)
    assert st["state"] == "checkpoint" and st["spent"]["sims"] == 16
    assert len(server.box.started) > ran
    out = json.loads(server.mission_stop("m1"))
    assert out["state"] == "stopped" and "nothing was written" in out["next"]
    assert server.mission_continue("m1").startswith("[refused] mission m1 is stopped")


def test_going_on_needs_confirm_when_writes_are_confirmed(server, monkeypatch) -> None:
    server.clear()
    start(server, spec=IMPOSSIBLE, budget={"sims": 8})
    wait(server)
    monkeypatch.setattr(server.SESSION.cfg.safety, "confirm_writes", True)
    assert server.mission_continue("m1", more_sims=8).startswith("[policy]")
    assert server.SESSION.missions["m1"].state == "checkpoint"


def test_rounds_whose_logs_report_trouble_are_not_read(server) -> None:
    server.clear()
    server.box.trouble_from = 2             # round 1 is clean, then convergence fails
    start(server)
    st = wait(server)
    assert st["state"] == "checkpoint", st
    assert st["question"]["why"] == "failing" and st["spent"]["rounds"] == 3
    assert "check_sim_log" in st["question"]["text"]
    assert "convergence" in st["question"]["text"]
    usable = [e["usable"] for e in st["events"] if e["kind"] == "round_done"]
    assert usable[-2:] == [0, 0]            # the troubled rounds were not read
    server.box.trouble_from = 99
    json.loads(server.mission_continue("m1", confirm=True))
    assert wait(server)["outcome"] == "proposal"


def test_a_bench_with_no_clean_round_says_what_its_log_said(server) -> None:
    server.clear()
    server.box.trouble_from = 1
    start(server)
    st = wait(server)
    assert st["state"] == "failed" and st["question"]["why"] == "no_numbers"
    assert "convergence" in st["question"]["text"] and "nothing was written" in st["next"]


def test_the_best_point_is_run_at_every_corner(server) -> None:
    server.clear()
    start(server, corners=CORNERS)
    st = wait(server)
    assert st["outcome"] == "proposal" and st["verification"]["pass"]
    script = server.box.files[server.box.started[-1]]
    assert len(RUN_RE.findall(script)) == 2 and "process=ss" in script
    assert st["last_round_files"]["label"] == "m1_verify" or \
        st["last_round_files"]["label"].endswith("_verify")


def test_a_corner_that_fails_ends_in_a_question(server) -> None:
    server.clear()
    server.box.corner["ss"] = 0.01          # the slow corner has no bandwidth
    start(server, corners=CORNERS)
    st = wait(server)
    assert st["state"] == "done" and st["outcome"] == "question"
    assert st["question"]["why"] == "corners"
    worst = st["verification"]["metrics"]["ugbw_hz"]["worst_corner"]
    assert worst["process"] == "ss"


# ---------------------------------------------------------- the session lock
def test_a_mission_never_types_in_the_middle_of_a_tool(server) -> None:
    server.clear()
    with server.SESSION.lock:               # a tool running on this thread
        start(server)
        time.sleep(0.3)
        assert server.box.started == []     # the mission's first step waits
    assert wait(server)["outcome"] == "proposal"


def test_stop_reaches_a_mission_while_a_tool_holds_the_lock(server) -> None:
    """The panic button and mission_stop do not queue behind the lock."""
    server.clear()
    server.box.finish = False
    start(server)
    until(lambda: server.box.started)
    held, release = threading.Event(), threading.Event()

    def tool() -> None:
        with server.SESSION.lock:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=tool)
    holder.start()
    held.wait(10)
    try:
        began = time.monotonic()
        out = server.stop("test")
        assert time.monotonic() - began < 1.0 and "Missions stopped: m1" in out
        assert server.SESSION.missions["m1"].wait(10)
        st = json.loads(asyncio.run(server.mission_status("m1")))
        assert st["state"] == "stopped" and "not read" in st["reason"]
    finally:
        release.set()
        holder.join(10)
        server.resume()


def test_mission_stop_returns_without_waiting(server) -> None:
    server.clear()
    server.box.finish = False
    start(server)
    until(lambda: server.box.started)
    with_lock = threading.Event()
    release = threading.Event()

    def tool() -> None:
        with server.SESSION.lock:
            with_lock.set()
            release.wait(10)

    holder = threading.Thread(target=tool)
    holder.start()
    with_lock.wait(10)
    try:
        began = time.monotonic()
        out = json.loads(server.mission_stop("m1"))
        assert time.monotonic() - began < 1.0
        assert out["state"] == "stopped" or out.get("stopping")
    finally:
        release.set()
        holder.join(10)
    assert server.SESSION.missions["m1"].wait(10)


# ---------------------------------------------------------------- status
def test_status_lists_waits_and_refuses(server) -> None:
    assert json.loads(asyncio.run(server.mission_status())) == {"missions": []}
    assert asyncio.run(server.mission_status("nope")).startswith("[not_found]")
    assert server.mission_continue("nope").startswith("[not_found]")
    assert server.mission_stop("nope").startswith("[not_found]")
    server.clear()
    start(server, spec=IMPOSSIBLE, budget={"sims": 8})
    wait(server)
    listed = json.loads(asyncio.run(server.mission_status()))["missions"]
    assert listed == [{"name": "m1", "state": "checkpoint", "stage": "sizing",
                       "question": "budget"}]
    assert asyncio.run(server.mission_status("m1", wait_s="soon")).startswith(
        "[bad_input]")
    st = json.loads(asyncio.run(server.mission_status("m1", events=0)))
    assert st["events"] == []



def test_a_waiting_status_answers_as_soon_as_the_mission_stops(server) -> None:
    """mission_status(wait_s) answers when the mission leaves "running" (a
    checkpoint, its end, a stop), not at its next one-second look: before
    2026-12-09 every wait ended up to a second late."""
    server.clear()
    server.box.finish = False                 # the first round never ends by itself
    start(server)
    m = server.SESSION.missions["m1"]
    timer = threading.Timer(0.3, m.stop)
    timer.start()
    began = time.monotonic()
    out = wait(server, wait_s=30)
    took = time.monotonic() - began
    timer.join()
    assert out["state"] == "stopped"
    assert took < 0.8, f"answered {took:.2f} s after the call, 0.3 s after the stop"
