"""Missions: the spec, the knobs and a budget, given once.

Sizing a block through the tools is a loop the agent turns by hand: write a
round's script, run it, read its log, step the optimiser, and again. Each
turn of that loop is three tool calls, so three model turns, and Bayesian
sizing of a five-transistor OTA took a median of 23.5 rounds on SKY130
(``benchmark/design``): about 70 calls before the answer. A mission turns the
loop itself, inside the server, and comes back with a proposal or a question.

What a mission does:

1. **Sizes.** It drives the engine the step-by-step tools run
   (``bayesopt.BayesOpt`` behind ``bo_*``, ``optimiser.Optimisation`` behind
   ``optimise_*``), with their fences and their meaning of better: a round's
   script, run; its log followed until it ends; its table read; a step.
2. **Verifies,** if corners were given: the best point at every corner, as
   one script, and the worst case of each spec metric
   (``corners.summarise_corners``). That checks a proposal, not the design,
   so it is not recorded in the ledger.
3. **Ends in a proposal.** Nothing is written to the design; applying the
   values is the designer's call (``tx_begin``, ``tx_stage``, ``tx_commit``).

It stops and asks, at a **checkpoint**, when:

- its budget (simulations, or minutes of its own running time) is spent and
  the spec is not met;
- two rounds in a row gave no usable number (a log that reports trouble, or
  every run failed): the bench needs a look, not more sizing;
- a round has waited for a simulator licence for longer than
  ``licence_wait_minutes``.

:meth:`Mission.resume` goes on from a checkpoint, with more budget if one is
given; :meth:`Mission.stop` ends a mission, and a round in flight is left to
finish but is not read. A round is never cut short: it is one script, so the
pattern search's last round can pass the budget by up to one round. The time
budget is checked between rounds.

A round in flight is looked at on a schedule timed by the rounds before it:
the mission learns how long a simulation takes, looks first just before the
round should end, then a little later each time. A look is never due sooner
than four times what the last one took, so reading a log never takes more
than a fifth of the channel's time.

Everything here is plain logic. The simulations go through the
:class:`Runner` a mission is given, the only part that knows about OCEAN,
Virtuoso or a channel; that is what lets the tests and the benchmark drive a
mission without a Virtuoso.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Protocol

from . import bayesopt, optimiser
from .corners import summarise_corners
from .ocean import SimTable
from .optimiser import EPS, Candidate, OptimiseError

METHODS = ("bayes", "pattern")
#: The most simulations a mission may be given: the Bayesian model is refitted
#: on every one of them each round (and ``surrogate.MAX_ROWS`` is 400 too).
MAX_SIMS = 400
MIN_SIMS = 8
MAX_MINUTES = 24 * 60.0
#: Rounds in a row with no usable number before a mission asks.
FAILED_ROUNDS = 2
#: The pattern search's own round limit, out of the way: the mission's budget
#: is what stops it.
PATTERN_ROUNDS = 400
#: Following a round in flight. With nothing timed yet, the first look comes
#: POLL_FIRST_S after the start; once a round has been timed, at POLL_EARLY of
#: the time the round should take, then every POLL_GAP of it, each gap
#: POLL_GROWTH times the last. No wait is longer than POLL_MAX_S, and none
#: shorter than POLL_MIN_S or POLL_COST_SHARE times what the last look cost.
POLL_FIRST_S = 0.25
POLL_EARLY = 0.9
POLL_GAP = 0.1
POLL_GROWTH = 1.5
POLL_MIN_S = 0.05
POLL_MAX_S = 60.0
POLL_COST_SHARE = 4.0
#: Reads of a round's log that fail in a row before the mission gives up.
LOG_FAILURES = 10
EVENTS_KEPT = 200
#: States: ready (made, not started), running, checkpoint (waiting for the
#: designer), and the three ends.
ENDED = ("done", "stopped", "failed")


class MissionError(ValueError):
    """A mission that will not start, or will not go on as asked."""


class Budget:
    """Simulations and minutes of running time; a checkpoint when spent."""

    def __init__(self, sims: int = 60, minutes: float = 120.0) -> None:
        self.sims, self.minutes = sims, minutes

    def as_dict(self) -> dict:
        return {"sims": self.sims, "minutes": self.minutes}


def number(value: Any, what: str) -> float:
    """VALUE as a float; refused if it is not a finite number (a bool is not)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise MissionError(f"{what} must be a number")
    return float(value)


def make_budget(spec: dict | None) -> Budget:
    """{"sims": 60, "minutes": 120}; either may be left out."""
    spec = dict(spec or {})
    unknown = sorted(set(spec) - {"sims", "minutes"})
    if unknown:
        raise MissionError(f"a budget is {{sims, minutes}}, not {', '.join(unknown)}")
    budget = Budget()
    if "sims" in spec:
        sims = number(spec["sims"], "budget sims")
        if sims != int(sims):
            raise MissionError("budget sims must be a whole number")
        budget.sims = int(sims)
    if "minutes" in spec:
        budget.minutes = number(spec["minutes"], "budget minutes")
    if not MIN_SIMS <= budget.sims <= MAX_SIMS:
        raise MissionError(f"budget sims: from {MIN_SIMS} to {MAX_SIMS}")
    if not 1 <= budget.minutes <= MAX_MINUTES:
        raise MissionError(f"budget minutes: from 1 to {MAX_MINUTES:.0f}")
    return budget


def meets(candidate: Candidate | None) -> bool:
    """Did this simulated point meet every limit of the spec?"""
    return (candidate is not None and candidate.score is not None
            and candidate.score[0] <= EPS)


class Sizing:
    """The engine a mission drives, behind one face."""

    def __init__(self, method: str, job: Any) -> None:
        if method not in METHODS:
            raise MissionError(f"method is one of {METHODS}")
        self.method, self.job = method, job

    def next(self) -> list[Candidate]:
        return self.job.next_batch() if self.method == "bayes" else self.job.next_round()

    def take(self, table: SimTable) -> dict:
        return self.job.take(table)

    @property
    def done(self) -> bool:
        return bool(self.job.done)

    @property
    def reason(self) -> str:
        return str(self.job.reason)

    @property
    def sims(self) -> int:
        if self.method == "bayes":
            return int(self.job.sims)
        return sum(len(h["candidates"]) for h in self.job.history)

    @property
    def best(self) -> Candidate | None:
        return self.job.best

    def result(self) -> dict:
        return self.job.result()

    def allow(self, sims: int) -> None:
        """Let the engine go on to SIMS simulations in all.

        The Bayesian engine stops itself at its own limit, which a mission
        sets to its budget; a stop for that reason is undone here. (A mission
        reaches a budget checkpoint only with a scored best point, so the
        other stop at that count, no number at all, cannot be the one.)"""
        if self.method != "bayes":
            return
        before = self.job.max_sims
        self.job.max_sims = sims
        if self.job.done and self.job.sims >= before and sims > before:
            self.job.done, self.job.reason = False, ""


def make_sizing(method: str, *, name: str, bench: str, variables: dict, spec: dict,
                objective: dict | None, budget: Budget, batch: int = 4,
                seed: int = 0) -> Sizing:
    """The engine, made as bo_start and optimise_start make it."""
    try:
        variables_ = optimiser.make_variables(variables)
        goal = optimiser.vet_objective(objective)
        if method == "bayes":
            job = bayesopt.BayesOpt(name=name, bench=bench, variables=variables_,
                                    spec=dict(spec), objective=goal,
                                    max_sims=budget.sims,
                                    batch=max(1, min(int(batch), 8)), seed=int(seed))
        elif method == "pattern":
            job = optimiser.Optimisation(name=name, bench=bench, variables=variables_,
                                         spec=dict(spec), objective=goal,
                                         max_rounds=PATTERN_ROUNDS)
        else:
            raise MissionError(f"method is one of {METHODS}")
    except OptimiseError as exc:
        raise MissionError(str(exc)) from exc
    return Sizing(method, job)


class Poll:
    """What a runner saw of a round in flight."""

    def __init__(self, finished: bool, usable: bool = True,
                 waiting_for_licence: bool = False, detail: str = "") -> None:
        self.finished, self.usable = finished, usable
        self.waiting_for_licence, self.detail = waiting_for_licence, detail


class Runner(Protocol):
    """Where a mission's simulations run. Each method may block on a channel."""

    def submit(self, label: str, candidates: list[Candidate]) -> Any:
        """Start one round: every candidate a run of one script."""

    def submit_verify(self, label: str, values: dict[str, float]) -> Any:
        """Start the point VALUES at every corner, as one script."""

    def poll(self, handle: Any) -> Poll:
        """Has the round ended, and can its numbers be believed?"""

    def collect(self, handle: Any) -> SimTable:
        """The round's results table, once it has ended."""


class Mission:
    """One mission: sizes, verifies if asked, and ends in a proposal.

    Thread-safe for one driving thread (:meth:`drive`) and any number of
    readers (:meth:`status`, :meth:`wait`) and controllers (:meth:`resume`,
    :meth:`stop`). The driving thread never holds the mission's lock while it
    waits on the runner."""

    def __init__(self, name: str, sizing: Sizing, spec: dict, budget: Budget,
                 runner: Runner, *, verify: bool = False,
                 licence_wait_minutes: float = 10.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] | None = None,
                 on_event: Callable[[dict], None] | None = None) -> None:
        self.name, self.sizing, self.spec, self.budget = name, sizing, dict(spec), budget
        self.runner, self.verify = runner, verify
        self.licence_wait_minutes = float(licence_wait_minutes)
        self.clock, self.on_event = clock, on_event
        self._stop = threading.Event()
        #: Waits between polls; by default the stop flag's own wait, so a stop
        #: is acted on at once rather than at the end of a long wait.
        self.sleep = sleep or self._stop.wait
        self._cond = threading.Condition()
        self.state = "ready"
        self.stage = "sizing"
        self.outcome = ""
        self.reason = ""
        self.question: dict | None = None
        self.verification: dict | None = None
        self.rounds = 0
        self.failed_in_a_row = 0
        self.events: list[dict] = []
        self.inflight: dict | None = None
        #: What the last log that reported trouble said, for the question.
        self.last_trouble = ""
        #: Seconds a simulation took in the last sizing round (None until one
        #: is timed), and what the last look at a round cost.
        self.per_run_s: float | None = None
        self.poll_cost_s = 0.0
        self._created = clock()
        self._spent_s = 0.0
        self._since: float | None = None

    # -- control ------------------------------------------------------------
    def start(self) -> None:
        """Mark it running; the caller then runs :meth:`drive` (a thread)."""
        with self._cond:
            if self.state != "ready":
                raise MissionError(f"mission {self.name} is {self.state}")
            self.state, self._since = "running", self.clock()
        self._event("started", f"{self.sizing.method} sizing within "
                    f"{self.budget.sims} simulations and {self.budget.minutes:g} minutes"
                    + (", then the best point at every corner" if self.verify else ""))

    def resume(self, more_sims: int = 0, more_minutes: float = 0.0) -> None:
        """Go on from a checkpoint, with more budget if given; then :meth:`drive`."""
        more_sims_f = number(more_sims, "more_sims")
        more_minutes = number(more_minutes, "more_minutes")
        if more_sims_f < 0 or more_minutes < 0 or more_sims_f != int(more_sims_f):
            raise MissionError("more_sims is a whole number, more_minutes a number; "
                               "neither below 0")
        add = int(more_sims_f)
        with self._cond:
            if self.state != "checkpoint":
                raise MissionError(f"mission {self.name} is {self.state}, not waiting "
                                   "at a checkpoint")
            sims, minutes = self.budget.sims + add, self.budget.minutes + more_minutes
            if sims > MAX_SIMS or minutes > MAX_MINUTES:
                raise MissionError(f"a mission's budget is at most {MAX_SIMS} "
                                   f"simulations and {MAX_MINUTES:.0f} minutes")
            why = (self.question or {}).get("why")
            if why == "budget" and (self.sizing.sims >= sims
                                    or self._minutes() >= minutes):
                raise MissionError(
                    f"still spent: {self.sizing.sims} of {sims} simulations, "
                    f"{self._minutes():.1f} of {minutes:g} minutes; give more_sims "
                    "or more_minutes")
            self.budget.sims, self.budget.minutes = sims, minutes
            self.sizing.allow(sims)
            if why == "failing":
                self.failed_in_a_row = 0
            self.question = None
            self.state, self._since = "running", self.clock()
            self._cond.notify_all()
        self._event("resumed", f"went on after the {why} checkpoint; budget now "
                    f"{sims} simulations and {minutes:g} minutes")

    def stop(self) -> None:
        """End it. A round in flight is left to finish and is not read."""
        with self._cond:
            self._stop.set()
            idle = self.state in ("ready", "checkpoint")
        if idle:
            self._end("stopped", "", "stopped by the designer")

    def wait(self, timeout: float) -> bool:
        """Block until it is not running (or TIMEOUT s pass); True if it is not."""
        with self._cond:
            return self._cond.wait_for(lambda: self.state != "running", timeout)

    # -- the loop -------------------------------------------------------------
    def drive(self) -> None:
        """Run until a checkpoint, the end or a stop. Call again after resume()."""
        with self._cond:
            if self.state != "running":
                return
        try:
            while self._step():
                pass
        except Exception as exc:  # noqa: BLE001 - a channel or a bug: say so and end
            self._end("failed", "", f"{type(exc).__name__}: {exc}")

    def _step(self) -> bool:
        if self._stop.is_set():
            self._end("stopped", "", "stopped by the designer"
                      + ("; the round in flight was left to finish and was not read"
                         if self.inflight else ""))
            return False
        if self.inflight is not None:
            return self._follow()
        if self.stage == "sizing":
            return self._size()
        if self.stage == "verifying":
            return self._start_verify()
        return False

    def _spent(self) -> bool:
        return (self.sizing.sims >= self.budget.sims
                or self._minutes() >= self.budget.minutes)

    def _size(self) -> bool:
        if self.sizing.done or self._spent():
            return self._sized()
        with self._cond:
            cands = self.sizing.next()
        if not cands:
            return True                     # the engine finished; next step sees it
        self.rounds += 1
        label = f"m_{self.name}_{self.rounds}"
        handle = self.runner.submit(label, cands)
        self.inflight = self._flight("size", label, handle, cands)
        self._event("round", f"round {self.rounds}: {len(cands)} simulations started",
                    round=self.rounds, label=label, runs=len(cands))
        return True

    def _sized(self) -> bool:
        """Sizing has ended (or its budget has): verify, ask or propose."""
        best, s = self.sizing.best, self.sizing
        if best is None or best.score is None:
            said = f" (the last log: {self.last_trouble})" if self.last_trouble else ""
            self._end("failed", "question",
                      s.reason or "no simulation produced every number the spec needs",
                      question={"why": "no_numbers", "text": (
                          f"no simulation produced every number the spec needs{said}: "
                          "check the bench (check_sim_log on a round's log) before "
                          "sizing")})
            return False
        if not meets(best):
            budget_ran_out = not s.done or s.sims >= self.budget.sims
            if budget_ran_out:
                self._pause("budget", (
                    f"the spec is not met after {s.sims} simulations and "
                    f"{self._minutes():.1f} minutes. mission_continue with more_sims "
                    "or more_minutes to search on, or mission_stop and change the "
                    "bounds or the spec with the designer"),
                    best=_best_dict(best))
                return False
            self._end("done", "question", s.reason, question={"why": "spec_not_met", "text": (
                f"{s.reason}, and the best point does not meet the spec: the bounds "
                "or the spec need the designer")})
            return False
        if self.verify:
            self.stage = "verifying"
            return True
        self._end("done", "proposal", self._why_sizing_ended())
        return False

    def _why_sizing_ended(self) -> str:
        s = self.sizing
        # The Bayesian engine's own limit is the budget, so its "used its N
        # simulations" is this; a pattern search that converged says so itself.
        if s.sims >= self.budget.sims and not (s.method == "pattern" and s.done):
            return (f"its budget of {self.budget.sims} simulations was spent before "
                    "the search converged")
        if not s.done:
            return (f"its budget of {self.budget.minutes:g} minutes was spent before "
                    "the search converged")
        return s.reason

    def _start_verify(self) -> bool:
        best = self.sizing.best
        label = f"m_{self.name}_verify"
        handle = self.runner.submit_verify(label, dict(best.values))
        self.inflight = self._flight("verify", label, handle, [])
        self._event("verify", "the best point at every corner: started", label=label)
        return True

    def _flight(self, kind: str, label: str, handle: Any, cands: list) -> dict:
        """A round just started, and when to look at it first."""
        first, gap = self._schedule(len(cands))
        now = self.clock()
        return {"kind": kind, "label": label, "handle": handle, "candidates": cands,
                "started": now, "due": now + first, "interval": gap, "polls": 0,
                "licence_since": None, "queued": False, "read_failures": 0}

    def _schedule(self, runs: int) -> tuple[float, float]:
        """The first look at a round of RUNS simulations, and the gap after it."""
        if self.per_run_s is None or not runs:
            first = gap = POLL_FIRST_S
        else:
            expected = self.per_run_s * runs
            first, gap = POLL_EARLY * expected, POLL_GAP * expected
        return self._bounded(first), self._bounded(gap)

    def _bounded(self, wait: float) -> float:
        return min(max(wait, POLL_MIN_S, POLL_COST_SHARE * self.poll_cost_s), POLL_MAX_S)

    def _follow(self) -> bool:
        f = self.inflight
        wait = f["due"] - self.clock()
        if wait > 0:
            self.sleep(wait)
            return True                     # the next step looks, or sees a stop
        looked = self.clock()
        try:
            poll = self.runner.poll(f["handle"])
            f["read_failures"] = 0
        except Exception as exc:  # noqa: BLE001 - a log not there yet, a channel hiccup
            f["read_failures"] += 1
            if f["read_failures"] >= LOG_FAILURES:
                raise MissionError(f"the log of {f['label']} could not be read "
                                   f"{LOG_FAILURES} times in a row: {exc}") from exc
            poll = Poll(finished=False)
        self.poll_cost_s = max(0.0, self.clock() - looked)
        f["polls"] += 1
        if not poll.finished:
            now = self.clock()
            if poll.waiting_for_licence:
                f["queued"] = True
                f["licence_since"] = f["licence_since"] if f["licence_since"] is not None else now
                if now - f["licence_since"] >= self.licence_wait_minutes * 60:
                    f["licence_since"] = None
                    self._pause("licence", (
                        f"{f['label']} has waited {self.licence_wait_minutes:g} minutes "
                        "for a simulator licence. mission_continue to keep waiting, or "
                        "mission_stop"))
                    return False
            else:
                f["licence_since"] = None
            f["due"] = now + f["interval"]
            f["interval"] = self._bounded(f["interval"] * POLL_GROWTH)
            return True
        if f["kind"] == "size" and f["candidates"] and not f["queued"]:
            # A round that queued for a licence times the queue, not the runs.
            # Timed to the start of the look that found it finished: the
            # look's own time is not the round's. Counted, it compounded
            # through POLL_EARLY, and on rounds shorter than ten looks the
            # estimate climbed to about ten looks' time, so every round was
            # read late (the sizing race, at 20 ms a round trip).
            self.per_run_s = (looked - f["started"]) / len(f["candidates"])
        if f["kind"] == "size":
            return self._took(f, poll)
        return self._verified(f, poll)

    def _took(self, f: dict, poll: Poll) -> bool:
        # A log that reports trouble makes nothing in the round believable.
        table = self.runner.collect(f["handle"]) if poll.usable else SimTable()
        if not poll.usable and poll.detail:
            self.last_trouble = poll.detail
        with self._cond:
            self.sizing.take(table)
            self.inflight = None
        scored = [c for c in f["candidates"] if c.score is not None]
        best = self.sizing.best
        self._event("round_done", (
            f"round {self.rounds}: {len(scored)} of {len(f['candidates'])} usable; "
            f"{self.sizing.sims} simulations so far"
            + (f"; {poll.detail}" if not poll.usable and poll.detail else "")),
            round=self.rounds, sims=self.sizing.sims, usable=len(scored),
            best=dict(best.values) if best else None, meets_spec=meets(best),
            seconds=round(self.clock() - f["started"], 1))
        if scored:
            self.failed_in_a_row = 0
            return True
        self.failed_in_a_row += 1
        if self.failed_in_a_row >= FAILED_ROUNDS and not self.sizing.done:
            self._pause("failing", (
                f"{FAILED_ROUNDS} rounds in a row gave no usable number"
                + (f" (the last log: {poll.detail})" if poll.detail else "")
                + ". Read the last round's log with check_sim_log, then "
                "mission_continue or mission_stop"), label=f["label"])
            return False
        return True

    def _verified(self, f: dict, poll: Poll) -> bool:
        self.inflight = None
        if poll.usable:
            summary = summarise_corners(self.runner.collect(f["handle"]), self.spec)
        else:
            summary = {"pass": False, "headline": "the corner run's log reports "
                       f"trouble: {poll.detail or 'see its log'}; this is not a pass"}
        summary["label"] = f["label"]
        self.verification = summary
        if summary["pass"]:
            self._end("done", "proposal",
                      f"{self._why_sizing_ended()}; verified: {summary['headline']}")
        else:
            self._end("done", "question", f"{self._why_sizing_ended()}; at the corners: "
                      f"{summary['headline']}", question={"why": "corners", "text": (
                          "the best point meets the spec at the nominal condition but "
                          f"not at every corner: {summary['headline']}. Size again with "
                          "that corner's models as the bench's, or ask the designer")})
        return False

    # -- state ----------------------------------------------------------------
    def _minutes(self) -> float:
        running = self.clock() - self._since if self._since is not None else 0.0
        return (self._spent_s + running) / 60.0

    def _settle(self) -> None:
        if self._since is not None:
            self._spent_s += self.clock() - self._since
            self._since = None

    def _pause(self, why: str, text: str, **data: Any) -> None:
        # Decided under the lock stop() sets its flag under: a stop either
        # finds the checkpoint (and ends it) or is found here.
        with self._cond:
            stopped = self._stop.is_set()
            if not stopped:
                self._settle()
                self.state = "checkpoint"
                self.question = {"why": why, "text": text, **data}
                self._cond.notify_all()
        if stopped:
            self._end("stopped", "", "stopped by the designer")
            return
        self._event("checkpoint", text, why=why)

    def _end(self, state: str, outcome: str, reason: str,
             question: dict | None = None) -> None:
        with self._cond:
            if self.state in ENDED:
                return
            self._settle()
            self.state, self.outcome, self.reason = state, outcome, reason
            self.question, self.stage = question, "finished"
            self._cond.notify_all()
        self._event(state, reason, outcome=outcome)

    def _event(self, kind: str, text: str, **data: Any) -> None:
        entry = {"t_s": round(self.clock() - self._created, 1), "kind": kind,
                 "text": text, **data}
        with self._cond:
            self.events.append(entry)
            del self.events[:-EVENTS_KEPT]
        if self.on_event is not None:
            self.on_event({"mission": self.name, **entry})

    def status(self, events: int = 10) -> dict:
        """Where it stands; at the end, the engine's own result too."""
        with self._cond:
            s = self.sizing
            out: dict = {"name": self.name, "method": s.method, "state": self.state,
                         "stage": self.stage, "budget": self.budget.as_dict(),
                         "spent": {"sims": s.sims, "rounds": self.rounds,
                                   "minutes": round(self._minutes(), 2)}}
            if self._stop.is_set() and self.state not in ENDED:
                out["stopping"] = True      # its thread ends at its next step
            if self.inflight is not None:
                f = self.inflight
                out["in_flight"] = {
                    "label": f["label"], "runs": len(f["candidates"]) or None,
                    "for_s": round(self.clock() - f["started"], 1),
                    "polls": f["polls"],
                    "waiting_for_licence": f["licence_since"] is not None}
            best = s.best
            if best is not None:
                out["best_so_far"] = _best_dict(best)
            if self.question:
                out["question"] = dict(self.question)
            if self.state in ENDED:
                out.update(outcome=self.outcome, reason=self.reason, result=s.result())
            if self.verification is not None:
                out["verification"] = self.verification
            out["events"] = [dict(e) for e in self.events[-events:]] if events else []
            return out


def _best_dict(best: Candidate) -> dict:
    return {**best.as_dict(), "meets_spec": meets(best)}


def launch(mission: Mission) -> threading.Thread:
    """Drive MISSION on a thread of its own (a daemon: it ends with the server)."""
    thread = threading.Thread(target=mission.drive, name=f"mission-{mission.name}",
                              daemon=True)
    thread.start()
    return thread
