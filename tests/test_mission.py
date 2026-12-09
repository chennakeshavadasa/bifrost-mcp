"""Missions: the loop a mission turns, its budget, its checkpoints, its stop.

The runner is a fake and so is the clock: the "circuit" is the optimiser
tests' invented smooth plant, every round ends at once or after the polls a
test asks for, and minutes pass only when a test says so. What a mission
proposes is compared with the same engine stepped by hand, as the tools
step it.
"""

from __future__ import annotations

import threading

import pytest

from bifrost_mcp import mission
from bifrost_mcp.mission import Budget, MissionError, Poll
from bifrost_mcp.ocean import SimRow, SimTable
from test_optimiser import POWER, SPEC, VARS, plant

BENCH = "agent_scratch/ota_tb_ideal"


def metrics(values: dict) -> dict:
    return plant(values["w_in"], values["l_in"])


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeRunner:
    """Rounds end after POLLS polls; a round's log may be unusable or wait
    for a licence; the corners scale the plant's bandwidth."""

    def __init__(self, *, polls: int = 1, usable=lambda h: True,
                 licence=lambda h: False, corners: dict | None = None,
                 per_round_s: float = 0.0, clock: Clock | None = None) -> None:
        self.polls, self.usable, self.licence = polls, usable, licence
        self.corners = corners or {"tt": 1.0, "ss": 0.9, "ff": 1.1}
        self.per_round_s, self.clock = per_round_s, clock
        self.rounds: list[dict] = []
        self.collected: list[str] = []

    def submit(self, label, candidates):
        handle = {"label": label, "cands": list(candidates), "polls": 0,
                  "n": len(self.rounds) + 1}
        self.rounds.append(handle)
        if self.clock is not None:
            self.clock.t += self.per_round_s
        return handle

    def submit_verify(self, label, values):
        handle = {"label": label, "values": dict(values), "polls": 0, "verify": True,
                  "n": len(self.rounds) + 1}
        self.rounds.append(handle)
        return handle

    def poll(self, handle):
        handle["polls"] += 1
        if self.licence(handle):
            return Poll(False, waiting_for_licence=True)
        if handle["polls"] < self.polls:
            return Poll(False)
        ok = self.usable(handle)
        return Poll(True, usable=ok, detail="" if ok else "the log reports a convergence problem")

    def collect(self, handle):
        self.collected.append(handle["label"])
        if handle.get("verify"):
            rows = []
            for name, scale in self.corners.items():
                m = metrics(handle["values"])
                m["ugbw_hz"] *= scale
                rows.append(SimRow(f"{handle['label']}_{name}", "ok", metrics=m,
                                   extra={"corner": name}))
            return SimTable(bench=BENCH, rows=rows, complete=True)
        rows = [SimRow(c.label, "ok", metrics=metrics(c.values)) for c in handle["cands"]]
        return SimTable(bench=BENCH, rows=rows, complete=True)


def sizing(method="bayes", sims=40, spec=SPEC, seed=0):
    return mission.make_sizing(method, name="m", bench=BENCH, variables=VARS,
                               spec=spec, objective=POWER, budget=Budget(sims, 120),
                               seed=seed)


def new(runner=None, *, method="bayes", sims=40, minutes=120.0, spec=SPEC, clock=None,
        **kw) -> mission.Mission:
    clock = clock or Clock()
    m = mission.Mission("m", sizing(method, sims, spec), spec, Budget(sims, minutes),
                        runner or FakeRunner(), clock=clock, sleep=clock.sleep, **kw)
    m.start()
    return m


def by_hand(method="bayes", sims=40, spec=SPEC):
    """The same engine stepped as the tools step it, one table a round."""
    s = sizing(method, sims, spec)
    runner = FakeRunner()
    while not s.done and s.sims < sims:
        cands = s.next()
        if not cands:
            break
        s.take(runner.collect(runner.submit("r", cands)))
    return s


# ---------------------------------------------------------------- the answer
@pytest.mark.parametrize("method", ["bayes", "pattern"])
def test_a_mission_proposes_what_the_steps_reach(method) -> None:
    m = new(method=method)
    m.drive()
    hand = by_hand(method)
    out = m.status()
    assert out["state"] == "done" and out["outcome"] == "proposal"
    assert out["result"]["best"]["values"] == hand.best.values
    assert out["spent"]["sims"] == hand.sims
    assert out["best_so_far"]["meets_spec"] is True
    assert out["result"]["meets_spec"] is True


def test_every_round_is_one_submit_and_every_table_is_read() -> None:
    runner = FakeRunner(polls=3)
    m = new(runner)
    m.drive()
    assert len(runner.rounds) == m.rounds == len(runner.collected)
    assert all(h["polls"] == 3 for h in runner.rounds)
    assert [e["kind"] for e in m.events].count("round") == m.rounds


def test_the_proposal_is_never_a_write() -> None:
    """The runner is the only way out of a mission, and it only simulates."""
    assert set(mission.Runner.__dict__) >= {"submit", "submit_verify", "poll", "collect"}
    assert not any(name.startswith(("set", "write", "apply", "commit"))
                   for name in mission.Runner.__dict__)


# ----------------------------------------------------------------- the budget
#: The plant's gain tops out at 54 dB, in the corner of the box.
IMPOSSIBLE = {"gain_db": {"min": 60}, "ugbw_hz": {"min": 50e6}}


def test_a_spent_budget_with_the_spec_unmet_asks_then_goes_on() -> None:
    m = new(sims=8, spec=IMPOSSIBLE)
    m.drive()
    out = m.status()
    assert out["state"] == "checkpoint" and out["question"]["why"] == "budget"
    assert out["spent"]["sims"] == 8 and out["question"]["best"]["meets_spec"] is False
    with pytest.raises(MissionError, match="still spent"):
        m.resume()
    m.resume(more_sims=12)
    m.drive()
    out = m.status()
    assert out["state"] == "checkpoint" and out["question"]["why"] == "budget"
    assert out["spent"]["sims"] == 20 and out["budget"]["sims"] == 20
    assert out["best_so_far"]["metrics"]["gain_db"] > 53      # it went to the corner


def test_a_search_that_converges_short_of_the_spec_asks_the_designer() -> None:
    m = new(method="pattern", sims=400, spec=IMPOSSIBLE)
    m.drive()
    out = m.status()
    assert out["state"] == "done" and out["outcome"] == "question"
    assert out["question"]["why"] == "spec_not_met" and "converged" in out["reason"]
    assert out["spent"]["sims"] < 400


def test_a_spent_budget_with_the_spec_met_proposes_and_says_it_stopped_early() -> None:
    m = new(sims=12)
    m.drive()
    out = m.status()
    assert out["state"] == "done" and out["outcome"] == "proposal"
    assert out["reason"] == ("its budget of 12 simulations was spent before the "
                             "search converged")
    assert out["result"]["meets_spec"] is True and out["spent"]["sims"] == 12


def test_minutes_count_only_while_running() -> None:
    clock = Clock()
    runner = FakeRunner(per_round_s=6 * 60, clock=clock)
    m = new(runner, spec=IMPOSSIBLE, minutes=10, clock=clock)
    m.drive()
    out = m.status()
    spent = out["spent"]["minutes"]
    assert out["state"] == "checkpoint" and out["question"]["why"] == "budget"
    assert out["spent"]["rounds"] == 2 and 12 <= spent < 14    # two rounds, and the looks
    clock.t += 3600                                   # the designer took an hour
    assert m.status()["spent"]["minutes"] == spent
    m.resume(more_minutes=30)
    assert m.status()["spent"]["minutes"] == pytest.approx(spent)


class TimedRunner(FakeRunner):
    """Each run takes RUN_S of the clock, after the round starts and after any
    licence queue (QUEUE_S, by round number); a look at a round costs LOOK_S."""

    def __init__(self, clock: Clock, run_s: float, look_s: float = 0.0,
                 queue_s: dict[int, float] | None = None, **kw) -> None:
        super().__init__(clock=clock, **kw)
        self.run_s, self.look_s, self.queue_s = run_s, look_s, queue_s or {}
        self.looks: list[tuple[int, float, float, bool]] = []

    def submit(self, label, candidates):
        handle = super().submit(label, candidates)
        handle["start"] = self.clock.t
        handle["queued_until"] = self.clock.t + self.queue_s.get(handle["n"], 0.0)
        handle["ends"] = handle["queued_until"] + self.run_s * len(handle["cands"])
        return handle

    def poll(self, handle):
        began = self.clock.t
        self.clock.t += self.look_s
        done = self.clock.t >= handle["ends"]
        self.looks.append((handle["n"], began, self.clock.t, done))
        if self.clock.t < handle["queued_until"]:
            return Poll(False, waiting_for_licence=True)
        return Poll(done)


def test_a_timed_round_is_read_as_it_ends() -> None:
    """The first round is looked at early and often; from the second on, the
    mission knows how long a run takes and looks just before the end."""
    clock = Clock()
    runner = TimedRunner(clock, run_s=10.0)
    m = new(runner, sims=24, clock=clock)
    m.drive()
    assert m.status()["state"] == "done"
    for handle in runner.rounds:
        looks = [lk for lk in runner.looks if lk[0] == handle["n"]]
        assert looks[-1][3] and not any(lk[3] for lk in looks[:-1])
        late = looks[-1][2] - handle["ends"]
        took = handle["ends"] - handle["start"]
        if handle["n"] == 1:
            assert looks[0][1] - handle["start"] == pytest.approx(mission.POLL_FIRST_S)
            continue
        assert len(looks) <= 3 and 0 <= late <= 0.2 * took, (handle["n"], looks)


def test_looks_never_take_more_than_a_fifth_of_the_channel() -> None:
    """A look that costs more than the runs (a slow channel) spaces the looks."""
    clock = Clock()
    runner = TimedRunner(clock, run_s=0.5, look_s=3.0)
    m = new(runner, sims=16, clock=clock)
    m.drive()
    gaps = [b[1] - a[2] for a, b in zip(runner.looks, runner.looks[1:])]
    assert gaps and min(gaps) >= mission.POLL_COST_SHARE * 3.0 - 1e-9


def test_a_look_s_own_time_is_not_counted_as_the_round_s() -> None:
    """Rounds shorter than ten looks (short runs, a slow channel): each round
    is first looked at by the later of its end and the looks' cost floor.
    Counting the look in the round's time made the estimate climb to ten
    looks' time, and every round was read late."""
    clock = Clock()
    runner = TimedRunner(clock, run_s=0.05, look_s=0.08)
    m = new(runner, sims=60, clock=clock)
    m.drive()
    assert m.status()["state"] == "done" and len(runner.rounds) >= 4
    floor = mission.POLL_COST_SHARE * runner.look_s
    for handle in runner.rounds[1:]:
        first = next(lk for lk in runner.looks if lk[0] == handle["n"])
        took = handle["ends"] - handle["start"]
        assert first[1] - handle["start"] <= max(took, floor) + 1e-9, (handle["n"], first)


def test_a_round_that_queued_for_a_licence_does_not_time_the_runs() -> None:
    clock = Clock()
    runner = TimedRunner(clock, run_s=10.0, queue_s={2: 600.0})
    m = new(runner, sims=16, clock=clock, licence_wait_minutes=60)
    m.drive()
    assert m.status()["state"] == "done" and len(runner.rounds) >= 3
    third = [lk for lk in runner.looks if lk[0] == 3]
    # Timed by round 1, not by round 2's queue: round 3 is read on time.
    assert third[-1][2] - runner.rounds[2]["ends"] <= 0.2 * 10.0 * 4


@pytest.mark.parametrize("budget, message", [
    ({"sims": 4}, "from 8"), ({"sims": 401}, "from 8"), ({"sims": 9.5}, "whole"),
    ({"sims": True}, "number"), ({"minutes": 0.5}, "from 1"), ({"hours": 2}, "not hours"),
    ({"minutes": float("nan")}, "number"),
])
def test_a_budget_is_vetted(budget, message) -> None:
    with pytest.raises(MissionError, match=message):
        mission.make_budget(budget)


def test_the_defaults_and_the_method_are_vetted() -> None:
    assert mission.make_budget(None).as_dict() == {"sims": 60, "minutes": 120.0}
    with pytest.raises(MissionError, match="method"):
        sizing("genetic")
    with pytest.raises(MissionError, match="at most 6"):
        mission.make_sizing("bayes", name="m", bench=BENCH, spec=SPEC, objective=None,
                            budget=Budget(), variables={f"v{i}": {"min": 1, "max": 2,
                                                                 "start": 1}
                                                        for i in range(7)})


# ------------------------------------------------------------- the checkpoints
def test_two_rounds_with_no_usable_number_ask_about_the_bench() -> None:
    runner = FakeRunner(usable=lambda h: h["n"] == 1)
    m = new(runner)
    m.drive()
    out = m.status()
    assert out["state"] == "checkpoint" and out["question"]["why"] == "failing"
    assert "convergence" in out["question"]["text"] and m.rounds == 3
    assert runner.collected == [runner.rounds[0]["label"]]      # trouble is not read
    runner.usable = lambda h: True
    m.resume()
    m.drive()
    assert m.status()["outcome"] == "proposal"


def test_a_bench_that_never_gives_a_number_ends_with_a_question() -> None:
    m = new(FakeRunner(usable=lambda h: False))
    m.drive()
    out = m.status()
    assert out["state"] == "failed" and out["question"]["why"] == "no_numbers"
    assert "the last log: the log reports a convergence problem" in out["question"]["text"]
    assert m.rounds == 1


def test_a_long_licence_wait_asks_and_continuing_waits_on() -> None:
    clock = Clock()
    busy = {"on": True, "polls": 0}

    def licence(handle):
        if handle["n"] == 2 and busy["on"]:
            busy["polls"] += 1
            return True
        return False

    m = new(FakeRunner(licence=licence), clock=clock, licence_wait_minutes=10)
    m.drive()
    out = m.status()
    assert out["state"] == "checkpoint" and out["question"]["why"] == "licence"
    assert out["in_flight"]["label"] == "m_m_2" and clock.t - 1000 >= 600
    first = busy["polls"]
    m.resume()                     # still busy: a fresh ten minutes, then it asks again
    m.drive()
    assert m.status()["question"]["why"] == "licence" and busy["polls"] > first
    busy["on"] = False             # the licence came free
    m.resume()
    m.drive()
    out = m.status()
    assert out["outcome"] == "proposal" and m.runner.rounds[1]["label"] == "m_m_2"


def test_stop_ends_it_and_the_round_in_flight_is_not_read() -> None:
    runner = FakeRunner(polls=10**9)                  # never ends
    m = mission.Mission("m", sizing(), SPEC, Budget(40, 120), runner)
    m.start()
    thread = mission.launch(m)
    for _ in range(500):
        if m.inflight is not None:
            break
        threading.Event().wait(0.01)
    m.stop()
    assert m.wait(10) and not thread.join(10)
    out = m.status()
    assert out["state"] == "stopped" and "not read" in out["reason"]
    assert runner.collected == []


def test_stop_at_a_checkpoint_ends_it_at_once() -> None:
    m = new(sims=8, spec=IMPOSSIBLE)
    m.drive()
    assert m.state == "checkpoint"
    m.stop()
    assert m.state == "stopped"
    with pytest.raises(MissionError, match="stopped"):
        m.resume(more_sims=10)


# ---------------------------------------------------------------- the corners
def test_the_best_point_is_verified_at_every_corner() -> None:
    runner = FakeRunner()
    m = new(runner, verify=True)
    m.drive()
    out = m.status()
    assert out["outcome"] == "proposal" and out["verification"]["pass"] is True
    assert out["verification"]["corners"] == 3
    last = runner.rounds[-1]
    assert last.get("verify") and last["values"] == out["result"]["best"]["values"]


def test_a_corner_that_fails_turns_the_proposal_into_a_question() -> None:
    m = new(FakeRunner(corners={"tt": 1.0, "ss": 0.2}), verify=True)
    m.drive()
    out = m.status()
    assert out["state"] == "done" and out["outcome"] == "question"
    assert out["question"]["why"] == "corners" and out["verification"]["pass"] is False
    assert out["verification"]["metrics"]["ugbw_hz"]["worst_corner"] == {"corner": "ss"}


# ------------------------------------------------------------ failure, threads
def test_a_runner_error_ends_the_mission_and_says_why() -> None:
    class Broken(FakeRunner):
        def submit(self, label, candidates):
            raise ConnectionError("the VNC link dropped")

    m = new(Broken())
    m.drive()
    out = m.status()
    assert out["state"] == "failed" and "VNC link dropped" in out["reason"]


def test_a_log_that_cannot_be_read_for_long_ends_it() -> None:
    class Unreadable(FakeRunner):
        def poll(self, handle):
            raise FileNotFoundError(handle["label"])

    m = new(Unreadable())
    m.drive()
    out = m.status()
    assert out["state"] == "failed" and "could not be read" in out["reason"]


def test_a_mission_runs_on_its_own_thread_and_can_be_waited_for() -> None:
    m = mission.Mission("m", sizing(), SPEC, Budget(40, 120), FakeRunner())
    seen: list[dict] = []
    m.on_event = seen.append
    m.start()
    mission.launch(m)
    assert m.wait(60)
    assert m.status()["outcome"] == "proposal"
    assert seen[0]["kind"] == "started" and seen[-1]["kind"] == "done"
    assert all(e["mission"] == "m" for e in seen)


def test_status_says_where_it_stands() -> None:
    m = new(FakeRunner(polls=10**9))
    m._step()
    m._step()
    out = m.status(events=1)
    assert out["state"] == "running" and out["stage"] == "sizing"
    assert out["in_flight"]["label"] == "m_m_1" and out["in_flight"]["runs"] >= 5
    assert len(out["events"]) == 1 and "result" not in out
