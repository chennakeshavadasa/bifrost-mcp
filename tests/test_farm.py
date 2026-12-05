"""Corners across several machines: the inventory, the probes, the licence
budget, the split, and the collated result.

The parts that decide something are pure and tested directly. The tools are
then driven end to end against a fake design server whose hosts share (or do
not share) one directory, because the property that matters most -- a host
that does not see the scripts is never planned onto, and every result names
its host -- only exists in the wrapper.
"""

from __future__ import annotations

import json
import re
import shlex

import pytest
from bifrost_mcp import farm
from bifrost_mcp.corners import summarise_corners
from bifrost_mcp.ocean import Run, parse_table
from bifrost_mcp.shell import ShellResult
from bifrost_mcp.transport import EXEC, READ

NONCE = "a" * 24


def host(name="h1", **kw) -> farm.Host:
    kw.setdefault("route", "via_primary")
    if kw["route"] != "primary":
        kw.setdefault("host", f"{name}.lab")
    return farm.Host(name=name, **kw)


def probe_text(nonce=NONCE, ocean="/tools/bin/ocean", cores="16",
               load="2.00 1.50 1.00 3/400 99", wrote="ok") -> str:
    return "\n".join([
        "AGFARM hostname eda-07", f"AGFARM ocean {ocean}", f"AGFARM cores {cores}",
        f"AGFARM load {load}", f"AGFARM nonce {nonce}", f"AGFARM wrote {wrote}"])


def state(name="h1", slots=1, cores="16", load="2.0 1 1 1/1 1", **kw) -> farm.HostState:
    return farm.parse_probe(host(name, slots=slots), probe_text(cores=cores, load=load),
                            ran=True, nonce=NONCE, ack_seen=True, how="test", **kw)


# ------------------------------------------------------------- inventory
@pytest.mark.parametrize("kwargs, message", [
    ({"route": "telnet"}, "route must be one of"),
    ({"route": "primary", "host": "eda2"}, "leave host empty"),
    ({"host": "me@eda2"}, "plain host name"),
    ({"host": ""}, "plain host name"),
    ({"slots": 0}, "slots"),
    ({"slots": 99}, "slots"),
    ({"port": 0}, "port"),
    ({"workdir": "/proj/my dir"}, "plain path"),
    ({"setup": "/x;rm"}, "plain path"),
    ({"ocean": "ocean; reboot"}, "command name or a plain path"),
    ({"user": "a b"}, "account name"),
])
def test_a_host_that_cannot_work_is_refused(kwargs, message) -> None:
    raw = {"name": "h1", "route": "via_primary", "host": "eda2", **kwargs}
    with pytest.raises(farm.FarmError, match=message):
        farm.Host(**raw).validate()


def test_a_misspelt_setting_is_refused_not_defaulted() -> None:
    with pytest.raises(farm.FarmError, match="unknown host setting"):
        farm.Host.from_dict({"name": "h1", "host": "eda2", "work_dir": "/proj"})


def test_bad_and_duplicate_entries_are_reported_not_dropped_silently() -> None:
    hosts, problems = farm.load_hosts([
        {"name": "a", "host": "eda1"}, {"name": "b", "route": "nope"},
        {"name": "a", "host": "eda3"}, "not a dict"])
    assert [h.name for h in hosts] == ["a"]
    assert len(problems) == 3
    assert any("used twice" in p for p in problems)


# ------------------------------------------------------------ the commands
def test_a_host_behind_the_design_server_is_reached_with_batch_mode_ssh() -> None:
    cmd = farm.wrap(host(user="nithin", port=2222), "printf 'x'; hostname")
    argv = shlex.split(cmd)
    assert argv[0] == "ssh" and "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert argv[-2] == "nithin@h1.lab" and "-p" in argv
    # The far side runs sh, whatever the account's login shell is.
    assert shlex.split(argv[-1]) == ["sh", "-c", "printf 'x'; hostname"]


def test_the_design_server_itself_runs_the_script_in_sh() -> None:
    assert shlex.split(farm.wrap(host(route="primary"), "nproc")) == ["sh", "-c", "nproc"]


def test_the_probe_reads_the_nonce_and_writes_the_ack_and_nothing_else() -> None:
    script = farm.probe_script(host(), "~/.bifrost/sim/.farm/p.nonce",
                               "~/.bifrost/sim/.farm/p-h1.ack", "ackack")
    assert "cat ~/.bifrost/sim/.farm/p.nonce" in script
    assert "printf '%s\\n' ackack > ~/.bifrost/sim/.farm/p-h1.ack" in script
    # One write (the ack); every other redirection only discards output.
    writes = re.findall(r"(?<![0-9])>\s*(\S+)", script)
    assert writes == ["~/.bifrost/sim/.farm/p-h1.ack"]
    assert "command -v ocean" in script


def test_a_setup_file_that_cannot_be_read_is_said_rather_than_fatal() -> None:
    script = farm.probe_script(host(setup="~/cad/env.sh"), "n", "a", "x")
    assert script.startswith("if test -r ~/cad/env.sh; then . ~/cad/env.sh")
    assert "AGFARM setup unreadable" in script


def test_a_shard_logs_everything_and_always_ends_with_the_done_marker() -> None:
    script = farm.launch_script(host(ocean="/tools/bin/ocean"), workdir="/proj/a",
                                script="~/.bifrost/sim/x/s0.ocn", log="~/.bifrost/sim/x/s0.log")
    inner = script[script.index("(") + 1:script.rindex(")")]
    assert inner.strip().startswith("exec >~/.bifrost/sim/x/s0.log 2>&1;")
    assert "cd /proj/a && /tools/bin/ocean -nograph -replay ~/.bifrost/sim/x/s0.ocn" in inner
    assert inner.strip().endswith("echo AG_OCEAN_DONE")
    assert script.endswith("&")


# --------------------------------------------------------------- the probes
def test_a_host_that_answers_and_shares_the_directory_is_usable() -> None:
    s = state(slots=4)
    assert s.usable and s.ocean_path == "/tools/bin/ocean"
    assert s.stack.choose(EXEC).name == "via_primary"
    assert s.stack.choose(READ).name == "shared_dir"
    assert s.slots == 4 and s.busy == pytest.approx(2.0 / 16)


@pytest.mark.parametrize("change, problem", [
    ({"nonce": "b" * 24}, "does not share the simulation directory"),
    ({"wrote": "failed"}, "does not reach the design server"),
    ({"ocean": "none"}, "not on PATH"),
])
def test_a_host_short_of_anything_is_not_usable_and_says_why(change, problem) -> None:
    s = farm.parse_probe(host(), probe_text(**change), ran=True, nonce=NONCE,
                         ack_seen=True, how="t")
    assert not s.usable
    assert any(problem in p for p in s.problems)


def test_an_ack_written_but_not_read_back_is_not_shared() -> None:
    s = farm.parse_probe(host(), probe_text(), ran=True, nonce=NONCE,
                         ack_seen=False, how="t")
    assert not s.usable and s.stack.choose(READ) is None


def test_a_host_that_did_not_answer_has_no_channel() -> None:
    s = farm.parse_probe(host(), "Host key verification failed.", ran=True,
                         nonce=NONCE, ack_seen=False, how="ssh from the design server")
    assert not s.usable and s.stack.choose(EXEC) is None
    assert "Host key verification failed" in s.as_dict()["transports"][0]["note"]


def test_slots_never_exceed_the_cores_a_host_has() -> None:
    s = state(slots=8, cores="4")
    assert s.slots == 4 and "4 cores" in s.as_dict()["note"]


# --------------------------------------------------------------- the budget
def test_the_licence_limit_leaves_some_for_the_team() -> None:
    b = farm.budget(free=5, leave_free=1, slots=12, max_parallel=8, runs=27)
    assert b.parallel == 4 and "licences" in b.reason


def test_runs_needing_two_tokens_halve_the_budget() -> None:
    b = farm.budget(free=9, leave_free=1, slots=12, max_parallel=8, runs=27,
                    tokens_per_run=2)
    assert b.parallel == 4


@pytest.mark.parametrize("free, leave", [(1, 1), (0, 0), (3, 5)])
def test_nothing_to_spare_is_refused(free, leave) -> None:
    b = farm.budget(free=free, leave_free=leave, slots=4, max_parallel=8, runs=9)
    assert b.parallel == 0 and "serially" in b.reason


def test_the_binding_limit_is_named() -> None:
    assert "host slots" in farm.budget(free=50, leave_free=1, slots=3,
                                       max_parallel=8, runs=27).reason
    assert "runs" in farm.budget(free=50, leave_free=1, slots=30,
                                 max_parallel=8, runs=2).reason


# ---------------------------------------------------------------- the split
def runs(n: int) -> list[Run]:
    return [Run(label=f"c{i}") for i in range(n)]


def test_slots_interleave_and_the_quietest_machine_comes_first() -> None:
    busy = state("busy", slots=2, load="15 1 1 1/1 1")
    calm = state("calm", slots=3, load="1 1 1 1/1 1")
    assert farm.slot_order([busy, calm]) == ["calm", "busy", "calm", "busy", "calm"]


def test_unusable_hosts_get_no_slots() -> None:
    bad = farm.parse_probe(host("bad"), probe_text(ocean="none"), ran=True,
                           nonce=NONCE, ack_seen=True, how="t")
    assert farm.slot_order([bad, state("ok")]) == ["ok"]
    with pytest.raises(farm.FarmError, match="no usable host"):
        farm.split(runs(3), [bad], 2, base="b", label="pvt", plan_id="x")


def test_corners_are_dealt_round_robin_so_no_shard_gets_all_the_slow_ones() -> None:
    pieces = farm.split(runs(7), [state("a", slots=2), state("b", slots=1)], 3,
                        base="~/.bifrost/sim/ota", label="pvt", plan_id="abc123")
    assert [s.runs for s, _ in pieces] == [["c0", "c3", "c6"], ["c1", "c4"], ["c2", "c5"]]
    assert {s.host for s, _ in pieces} == {"a", "b"}
    first = pieces[0][0]
    assert first.script == "~/.bifrost/sim/ota/pvt-abc123/s0.ocn"
    assert first.table.endswith("/s0.txt") and first.log.endswith("/s0.log")


def test_fewer_corners_than_slots_makes_no_empty_shard() -> None:
    pieces = farm.split(runs(2), [state("a", slots=4)], 4, base="b", label="pvt",
                        plan_id="x")
    assert len(pieces) == 2


# --------------------------------------------------------------- collation
def table(rows: list[tuple[str, str, float]], complete=True) -> str:
    lines = ["AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal tags=process,temp"]
    lines += [f"ROW run={run} process={run[:2]} temp=27 status={st} dc_gain_db={g}"
              for run, st, g in rows]
    if complete:
        lines.append(f"AGEND rows={len(rows)}")
    return "\n".join(lines)


def make_plan(groups: dict[str, list[str]]) -> farm.Plan:
    shards = [farm.Shard(i, h, labels, f"s{i}.ocn", f"s{i}.txt", f"s{i}.log", f"s{i}.d",
                         state="launched") for i, (h, labels) in enumerate(groups.items())]
    every = [r for labels in groups.values() for r in labels]
    return farm.Plan("p1", "pvt", "agent_scratch/ota_5t_tb_ideal", "d", every, shards,
                     farm.budget(free=9, leave_free=1, slots=4, max_parallel=8, runs=4),
                     {h: host(h) for h in groups})


def test_every_row_names_its_host_and_the_channel_it_was_read_over() -> None:
    plan = make_plan({"a": ["tt_27", "ff_27"], "b": ["ss_27"]})
    merged = farm.collate(plan, {
        0: parse_table(table([("tt_27", "ok", 60), ("ff_27", "ok", 61)])),
        1: parse_table(table([("ss_27", "ok", 52)]))}, {0: "sharedfs", 1: "ssh"})
    assert merged.complete and not merged.problems
    assert [r.run for r in merged.rows] == ["tt_27", "ff_27", "ss_27"]
    ss = merged.rows[2]
    assert ss.extra["host"] == "b" and ss.extra["read_over"] == "ssh"
    out = summarise_corners(merged, {"dc_gain_db": {"min": 50}})
    assert out["pass"]
    assert out["metrics"]["dc_gain_db"]["worst_corner"]["host"] == "b"


def test_a_shard_with_no_table_makes_its_corners_missing_not_absent() -> None:
    plan = make_plan({"a": ["tt_27"], "b": ["ss_27"]})
    merged = farm.collate(plan, {0: parse_table(table([("tt_27", "ok", 60)])), 1: None},
                          {0: "vnc"})
    assert not merged.complete
    assert merged.rows[1].status == "missing" and merged.rows[1].extra["host"] == "b"
    out = summarise_corners(merged, {"dc_gain_db": {"min": 50}})
    assert not out["pass"] and "ss_27" in out["did_not_complete"]


def test_rows_a_shard_was_not_given_or_gave_twice_are_dropped_and_said() -> None:
    plan = make_plan({"a": ["tt_27"]})
    merged = farm.collate(plan, {0: parse_table(table(
        [("tt_27", "ok", 60), ("tt_27", "ok", 10), ("zz_27", "ok", 1)]))}, {0: "vnc"})
    assert [r.run for r in merged.rows] == ["tt_27"]
    assert merged.rows[0].metrics["dc_gain_db"] == 60
    assert any("twice" in p for p in merged.problems)
    assert any("not given" in p for p in merged.problems)


def test_a_failing_host_stands_out_per_host() -> None:
    plan = make_plan({"a": ["tt_27"], "b": ["ss_27", "ff_27"]})
    merged = farm.collate(plan, {
        0: parse_table(table([("tt_27", "ok", 60)])),
        1: parse_table(table([("ss_27", "error", 0), ("ff_27", "error", 0)]))}, {})
    assert farm.per_host(merged)["b"]["ok"] == 0
    assert len(farm.per_host(merged)["b"]["not_ok"]) == 2


# ----------------------------------------------- the tools, end to end
LMSTAT = ("Users of Spectre:  (Total of 12 licenses issued;  "
          "Total of {used} licenses in use)\n")


class FakeLab:
    """A design server and its farm, sharing (or not) one directory."""

    def __init__(self, used: int = 7, unshared: tuple[str, ...] = ()) -> None:
        self.files: dict[str, bytes] = {}
        self.used = used
        self.unshared = set(unshared)
        self.commands: list[tuple[str, bool]] = []
        self.started: list[str] = []

    @staticmethod
    def _target(command: str) -> tuple[str, str]:
        argv = shlex.split(command)
        if argv[0] == "ssh":
            return argv[-2].split("@")[-1].split(".")[0], shlex.split(argv[-1])[2]
        if argv[:2] == ["sh", "-c"]:
            return "primary", argv[2]
        return "primary", command

    def run_command(self, command, *, confirm=False, timeout_s=120.0, workdir=None,
                    max_bytes=60_000):
        self.commands.append((command, confirm))
        if command.startswith("lmstat"):
            return ShellResult(command, 0, LMSTAT.format(used=self.used))
        if command.startswith("mkdir -p"):
            assert confirm
            return ShellResult(command, 0, "")
        where, script = self._target(command)
        shared = where not in self.unshared
        if "AGFARM hostname" in script:
            nonce_path = re.search(r"AGFARM nonce '; cat (\S+)", script).group(1)
            ack, ack_path = re.search(r"printf '%s\\n' (\S+) > (\S+)", script).groups()
            seen = self.files.get(nonce_path, b"none").decode().strip() if shared else "none"
            if shared:
                self.files[ack_path] = f"{ack}\n".encode()
            return ShellResult(command, 0, probe_text(nonce=seen))
        if "-nograph -replay" in script:
            self._simulate(where, script)
            return ShellResult(command, 0, "")
        raise AssertionError(f"unexpected command {command}")

    #: How a Monte Carlo shard behaves: "honest" honours ?startIter; "repeat"
    #: samples the same points on every machine; "local" numbers from 1.
    mc_mode = "honest"

    @staticmethod
    def _sample(i: int) -> float:
        """Iteration i's gain: a fixed, distinct value per point of the sequence."""
        return round(60.0 + 3.0 * ((i * 7919) % 1000 - 500) / 500.0 + i * 1e-4, 6)

    def _simulate_mc(self, ocn: str, text: str) -> None:
        first = int(re.search(r"\?startIter (\d+)", text).group(1))
        n = int(re.search(r"\?numIters (\d+)", text).group(1))
        lines = ["AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal kind=mc "
                 f"variation=mismatch iterations={n} start={first}"]
        for k in range(n):
            number = k + 1 if self.mc_mode == "local" else first + k
            point = k + 1 if self.mc_mode == "repeat" else first + k
            lines.append(f"ROW run=mc{number} status=ok iteration={number} "
                         f"dc_gain_db={self._sample(point)}")
        lines.append(f"AGEND rows={n}")
        self.files[ocn.replace(".ocn", ".txt")] = "\n".join(lines).encode()

    def _simulate(self, where: str, script: str) -> None:
        ocn = re.search(r"-replay (\S+);", script).group(1)
        log = re.search(r"exec >(\S+) 2>&1", script).group(1)
        if "monteCarlo(" in self.files[ocn].decode():
            self._simulate_mc(ocn, self.files[ocn].decode())
            self.files[log] = f"AGFARM running on {where}\nAG_OCEAN_DONE\n".encode()
            self.started.append(where)
            return
        labels = re.findall(r"^; run (\S+)$", self.files[ocn].decode(), re.MULTILINE)
        gain = {"tt": 60.0, "ff": 62.0, "ss": 51.0}
        rows = [(label, "ok", gain[label[:2]]) for label in labels]
        self.files[ocn.replace(".ocn", ".txt")] = table(rows).encode()
        self.files[log] = f"AGFARM running on {where}\nAG_OCEAN_DONE\n".encode()
        self.started.append(where)

    def put_remote(self, data, path, **_):
        self.files[path] = data
        return {"verified": True, "transport": "sharedfs"}

    def read_remote(self, path, *, max_bytes=2_000_000):
        from bifrost_mcp.transport import RemoteRead
        if path not in self.files:
            raise FileNotFoundError(path)
        return RemoteRead(self.files[path], "sharedfs", 0.0)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.config import Config
    from bifrost_mcp.journal import Journal

    cfg = Config()
    cfg.path = tmp_path / "config.json"
    cfg.farm.licence_feature = "Spectre"
    fake = FakeLab()
    monkeypatch.setattr(srv.SESSION, "cfg", cfg)
    monkeypatch.setattr(srv.SESSION.guard, "cfg", cfg)
    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "farm_states", {})
    monkeypatch.setattr(srv.SESSION, "farm_plans", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    monkeypatch.setattr(srv.SESSION, "run_command", fake.run_command)
    monkeypatch.setattr(srv.SESSION, "put_remote", fake.put_remote)
    monkeypatch.setattr(srv.SESSION, "read_remote", fake.read_remote)
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: {"verified": True})
    roles = {"VDD": {"supply": 0.9}, "VSS": {"ground": True},
             "inp": {"input": {"dc": 0.45, "ac": 0.5}},
             "inn": {"input": {"dc": 0.45, "ac": -0.5}},
             "out": {"output": True, "load_cap": 1e-12},
             "ibias": {"bias_current": 20e-6, "into_dut": True}}
    srv.plan_testbench("agent_scratch", "ota_5t", roles,
                       pins=["VDD", "VSS", "inp", "inn", "out", "ibias"])
    for name in ("eda1", "eda2", "eda3"):
        srv.farm_add_host(name, host=f"{name}.lab", slots=2, workdir="/proj/demo",
                          confirm=True)
    srv.lab = fake
    return srv


AC = {"ac": {"start": 1, "stop": 1e10, "dec": 20}}
PROCS = {p: [["/pdk/models.scs", p]] for p in ("tt", "ss", "ff")}
GAIN = [{"metric": "dc_gain_db", "net": "out"}]


def test_adding_a_machine_needs_the_designers_word_and_is_saved(lab) -> None:
    out = lab.farm_add_host("eda9", host="eda9.lab")
    assert out.startswith("[policy") and "confirm=true" in out
    assert "eda9" not in lab.SESSION.cfg.path.read_text()
    assert "eda1" in lab.SESSION.cfg.path.read_text()
    assert json.loads(lab.farm_remove_host("eda3"))["hosts"] == ["eda1", "eda2"]


def test_a_host_that_does_not_share_the_directory_is_never_planned_onto(lab) -> None:
    lab.lab.unshared = {"eda2"}
    hosts = json.loads(lab.farm_hosts(probe=True))
    usable = {h["name"]: h["usable"] for h in hosts["hosts"]}
    assert usable == {"eda1": True, "eda2": False, "eda3": True}
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [-40, 27, 125]))
    assert "eda2" not in plan["runs_per_host"]
    assert "eda2" in plan["unusable_hosts"]


def test_the_plan_is_sized_by_the_licences_free_now(lab) -> None:
    lab.lab.used = 8                     # 4 free, 1 left for the team
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [-40, 27, 125]))
    assert plan["budget"]["parallel"] == 3
    assert plan["budget"]["licence"]["free"] == 4
    assert len(plan["shards"]) == 3 and plan["runs"] == 9
    assert sorted(plan["runs_per_host"].values()) == [3, 3, 3]
    for shard in plan["shards"]:
        assert shard["script"] in lab.lab.files


def test_no_licences_to_spare_plans_nothing(lab) -> None:
    lab.lab.used = 11
    out = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [27]))
    assert out["planned"] is False and out["budget"]["parallel"] == 0
    assert not any(p.endswith(".ocn") for p in lab.lab.files)


def test_fanning_out_without_a_licence_feature_is_refused(lab) -> None:
    lab.SESSION.cfg.farm.licence_feature = ""
    out = lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [27])
    assert out.startswith("[bad_input]") and "licence" in out


def test_a_stated_count_is_labelled_as_stated(lab) -> None:
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [27],
                                    free_licences=3))
    assert "stated by the designer" in plan["budget"]["licence"]["source"]
    assert not any(c.startswith("lmstat") for c, _ in lab.lab.commands)


def test_run_status_collect_end_to_end_names_every_host(lab) -> None:
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [-40, 27, 125]))
    pid = plan["plan"]
    assert lab.farm_run(pid).startswith("[policy")          # no confirm, nothing started
    assert lab.lab.started == []
    dry = json.loads(lab.farm_run(pid, dry_run=True))
    assert dry["dry_run"] and all(c["command"].startswith("ssh ") for c in dry["would_start"])
    assert lab.lab.started == []

    ran = json.loads(lab.farm_run(pid, confirm=True))
    assert len(ran["launched"]) == len(plan["shards"])
    assert set(lab.lab.started) == set(plan["runs_per_host"])

    status = json.loads(lab.farm_status(pid))
    assert status["counts"]["finished"] == len(plan["shards"])
    assert status["next"].startswith("farm_collect")

    out = json.loads(lab.farm_collect(pid, {"dc_gain_db": {"min": 50}},
                                      block="agent_scratch/ota_5t"))
    assert out["pass"] and out["corners"] == 9
    worst = out["metrics"]["dc_gain_db"]["worst_corner"]
    assert worst["process"] == "ss" and worst["host"] in plan["runs_per_host"]
    assert worst["read_over"] == "sharedfs"
    assert sum(h["ok"] for h in out["per_host"].values()) == 9
    assert out["recorded"]["check"] == "pvt"


def test_shards_that_would_take_the_teams_licences_wait(lab) -> None:
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [-40, 27, 125]))
    pid = plan["plan"]
    lab.lab.used = 10                    # only 2 free now, 1 kept back
    ran = json.loads(lab.farm_run(pid, confirm=True))
    assert len(ran["launched"]) == 1 and len(ran["pending"]) == len(plan["shards"]) - 1
    assert "licences the team needs" in ran["note"]

    collected = json.loads(lab.farm_collect(pid, {"dc_gain_db": {"min": 50}}))
    assert collected["pass"] is False and collected["did_not_complete"]

    lab.lab.used = 0
    rest = json.loads(lab.farm_run(pid, confirm=True))
    assert len(rest["launched"]) == len(plan["shards"]) - 1
    assert json.loads(lab.farm_collect(pid, {"dc_gain_db": {"min": 50}}))["pass"]


def test_every_command_the_farm_sends_is_confirmed_or_read_only(lab) -> None:
    plan = json.loads(lab.farm_plan("ota_5t_tb_ideal", AC, GAIN, PROCS, [27]))
    lab.farm_run(plan["plan"], confirm=True)
    for command, confirmed in lab.lab.commands:
        assert confirmed or command.startswith("lmstat"), command


def test_an_unknown_plan_is_named(lab) -> None:
    out = lab.farm_status("nope")
    assert out.startswith("[farm]") and "no plan 'nope'" in out


def test_a_direct_ssh_host_gets_its_own_target_and_every_guard(monkeypatch) -> None:
    """The ssh route: this computer connects straight to the farm machine."""
    from types import SimpleNamespace

    from bifrost_mcp.config import Config
    from bifrost_mcp.guard import Guard

    cfg = Config()
    cfg.ssh.host = "design-server"          # the session's own SSH, not this host
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, b"8\n", b""

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("bifrost_mcp.sshlink.SshLink._paramiko", staticmethod(lambda: None))
    session = SimpleNamespace(cfg=cfg, guard=Guard(cfg))
    result, how = farm.run_on(session, host("eda4", route="ssh", user="nithin"), "nproc")
    assert result.stdout == "8\n" and how == "ssh to nithin@eda4.lab"
    assert seen["argv"][-2] == "nithin@eda4.lab"
    assert shlex.split(seen["argv"][-1]) == ["sh", "-c", "nproc"]


def test_the_farm_survives_a_restart(tmp_path) -> None:
    from bifrost_mcp.config import Config

    cfg = Config()
    cfg.farm.hosts = [host("eda1", slots=3, workdir="/proj/demo").as_dict()]
    cfg.farm.leave_free, cfg.farm.licence_feature = 2, "Spectre"
    again = Config.load(cfg.save(tmp_path / "c.json"))
    assert again.farm.hosts == cfg.farm.hosts
    assert (again.farm.leave_free, again.farm.licence_feature) == (2, "Spectre")
    assert farm.load_hosts(again.farm.hosts)[0][0].slots == 3


# ------------------------------------------- Monte Carlo across the farm
def test_iterations_are_split_into_contiguous_blocks_that_cover_the_run_once() -> None:
    shards = farm.split_iterations(200, [state("a", slots=2), state("b", slots=1)], 3,
                                   base="b", label="mc", plan_id="x")
    blocks = [(s.first, len(s.runs)) for s in shards]
    assert blocks == [(1, 67), (68, 67), (135, 66)]
    every = [r for s in shards for r in s.runs]
    assert every == [f"mc{i}" for i in range(1, 201)]
    assert len({s.host for s in shards}) == 2            # spread over both machines


def test_a_shard_runs_its_own_block_of_one_sequence() -> None:
    from bifrost_mcp.ocean import Measure, render_monte_carlo
    text = render_monte_carlo(lib="agent_scratch", cell="ota_5t_tb", analyses=AC,
                              measures=[Measure("dc_gain_db", "ymax(db20(v(\"/out\")))")],
                              iterations=67, start_iter=68, variation="mismatch",
                              results_dir="/r", table_path="/r/s1.txt")
    assert "?numIters 67 ?startIter 68 " in text
    assert "agMonteRows(agPort 68 67" in text and "for( i first first + n - 1" in text
    assert "start=68" in text


def _mc(lab, mode="honest", iterations=120, **collect):
    lab.lab.mc_mode = mode
    plan = json.loads(lab.farm_monte_carlo("ota_5t_tb_ideal", AC, GAIN,
                                           iterations=iterations,
                                           model_files=[["/pdk/models.scs", "mc"]]))
    pid = plan["plan"]
    assert json.loads(lab.farm_run(pid, confirm=True))["launched"]
    return plan, json.loads(lab.farm_collect(pid, {"dc_gain_db": {"min": 57.5}},
                                             block="agent_scratch/ota_5t", **collect))


def test_monte_carlo_across_the_farm_is_one_run_with_a_bounded_yield(lab) -> None:
    plan, out = _mc(lab, min_yield=0.5)
    assert plan["kind"] == "mc" and plan["runs"] == 120
    assert len(plan["shards"]) == plan["budget"]["parallel"] > 1
    assert out["iterations"] == 120 and out["usable"] == 120
    assert "duplicated_samples" not in out
    joint = out["joint"]
    assert joint["iterations"] == 120 and joint["yield_lower_bound"] < joint["yield"]
    assert sum(h["ok"] for h in out["per_host"].values()) == 120
    assert {b["iterations"] for b in out["blocks"].values()} == {
        s["iterations"] for s in plan["shards"]}
    assert out["recorded"]["check"] == "monte_carlo" and out["status"] == "pass"


def test_shards_that_repeat_each_others_samples_quote_no_yield(lab) -> None:
    _plan, out = _mc(lab, mode="repeat", min_yield=0.5)
    assert out["duplicated_samples"] and out["joint"] is None
    assert "yield" not in out["metrics"]["dc_gain_db"]
    assert out["headline"].startswith("not quoted") and out["status"] == "incomplete"


def test_a_release_that_numbers_from_one_leaves_the_run_incomplete(lab) -> None:
    _plan, out = _mc(lab, mode="local", min_yield=0.5)
    assert out["status"] == "incomplete"
    assert out["usable"] < out["iterations"] == 120
    assert any("which it was not given" in w for w in out["warnings"])


def test_monte_carlo_on_the_farm_needs_the_same_licence_sizing(lab) -> None:
    lab.lab.used = 11
    out = json.loads(lab.farm_monte_carlo("ota_5t_tb_ideal", AC, GAIN, iterations=50))
    assert out["planned"] is False and out["budget"]["parallel"] == 0
    assert lab.farm_monte_carlo("ota_5t_tb_ideal", AC, GAIN, iterations=1).startswith(
        "[bad_input]")
