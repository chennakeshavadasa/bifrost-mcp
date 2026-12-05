"""Corners across several machines instead of one after another on one.

A corner grid is embarrassingly parallel: twenty-seven runs that share
nothing but a bench. What makes spreading them out worth building carefully
is everything around the runs, not the runs:

* **Licences.** Twenty-seven runs on four machines are still twenty-seven
  simulator tokens, only all at once. A plan is sized from what the licence
  server says is free *now*, less what is left for the rest of the team, and
  is refused when that leaves nothing. Taking a team's licences is how a tool
  like this gets banned rather than adopted.
* **Provenance.** Every row of the collated table names the machine that
  produced it and the channel it was read over. A worst case that cannot be
  traced to a host cannot be rerun there when it looks wrong.
* **The shared directory.** Scripts are written once and read by every host;
  results are written by the hosts and read back here. That only works if
  every host sees the same directory, which is checked with a nonce both
  ways rather than assumed from a path that looks the same.

Each host is reached over a *route*:

``primary``
    The design server the session already drives, through whichever channel
    the session has (SSH or the VNC shell).
``via_primary``
    Another machine, reached by running ``ssh`` *on the design server*. Farm
    machines usually trust each other already, so this needs nothing opened
    from outside and no new service anywhere.
``ssh``
    Another machine, reached directly from this computer, where a site
    allows that.

Every host is described by its own transport :class:`~.transport.Stack`: one
probe for the route that executes commands, one for the shared directory that
carries files. A machine is another stack, so the rules that make a result
checkable on one machine (names its transport, PDK boundary, stop flag, rate
limit) hold on all of them.

Monte Carlo is split by iteration, not by seed: every shard runs the same
sampling sequence and takes its own contiguous block of it (OCEAN's
``?startIter``), so the shards together are one run of the whole count, and
each row carries its global iteration number. That is the only split under
which the merged yield means what a single run's would. It is also checked
rather than trusted, because OCEAN's options have varied between releases: a
shard that reports iterations outside its block is ignored for those rows,
and if one shard's samples repeat another's (:func:`duplicated_samples`), the
merge says so and no yield is quoted. A split that silently duplicated samples
would report a yield with twice the confidence it has.

Everything in this module is pure (strings in, decisions out) except
:func:`run_on`, which is the one place a command leaves for a host.
"""

from __future__ import annotations

import re
import secrets
import shlex
import time
from dataclasses import asdict, dataclass, field, fields

from . import sshlink
from .errors import VVError
from .ocean import Run, SimRow, SimTable
from .remote import sh_path
from .transport import EXEC, READ, WRITE, Probe, Stack

ROUTES = ("primary", "via_primary", "ssh")

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,252}$")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
#: A plain path: no spaces, quotes, globs or command substitution. ``~`` is
#: allowed at the start so home-relative paths keep their meaning.
PATH_RE = re.compile(r"^~?[A-Za-z0-9_./+-]+$")
#: The simulator command: a bare name on PATH, or a plain path.
OCEAN_RE = re.compile(r"^[A-Za-z0-9_./+~-]+$")

MAX_SLOTS = 16
#: A probe older than this is taken again before planning.
PROBE_FRESH_S = 600.0
#: The marker at the start of every line the probe prints.
MARK = "AGFARM"


class FarmError(VVError):
    code = "farm"
    hint = "farm_hosts lists the machines and why any of them cannot be used."


# --------------------------------------------------------------- inventory
@dataclass(frozen=True)
class Host:
    """One machine that may run simulations, as the designer described it."""

    name: str
    route: str = "via_primary"
    host: str = ""
    user: str = ""
    port: int = 22
    key_file: str = ""
    known_hosts: str = ""
    trust_on_first_use: bool = False
    #: Runs at once on this machine. Each one holds a simulator licence.
    slots: int = 1
    #: Where OCEAN is started: the directory holding the cds.lib that knows
    #: the bench's library. Empty means the directory Virtuoso was started in.
    workdir: str = ""
    #: The simulator front end: a name on PATH or a full path.
    ocean: str = "ocean"
    #: An sh-syntax file sourced first (module loads, licence variables). A
    #: csh file cannot be sourced by sh; point ``ocean`` at a wrapper instead.
    setup: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> Host:
        if not isinstance(raw, dict):
            raise FarmError(f"a host must be a dict, not {type(raw).__name__}")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            # A misspelt key would otherwise fall back to a default, and a
            # host that silently ignores its workdir runs against the wrong
            # cds.lib.
            raise FarmError(f"unknown host setting(s) {unknown}; known: {sorted(known)}")
        host = cls(**raw)
        host.validate()
        return host

    def validate(self) -> None:
        def bad(why: str) -> FarmError:
            return FarmError(f"host {self.name!r}: {why}")

        if not NAME_RE.match(str(self.name)):
            raise FarmError(f"host name {self.name!r} must be one short plain word")
        if self.route not in ROUTES:
            raise bad(f"route must be one of {list(ROUTES)}, not {self.route!r}")
        if self.route == "primary":
            if self.host:
                raise bad("the primary route is the design server itself; leave host empty")
        else:
            if not self.host or not HOST_RE.match(self.host) or "@" in self.host:
                raise bad("give a plain host name (the user goes in user, not host@)")
        if self.user and not USER_RE.match(self.user):
            raise bad(f"user {self.user!r} is not a plain account name")
        if not isinstance(self.port, int) or not 0 < self.port < 65536:
            raise bad(f"port {self.port!r} is not a port")
        if not isinstance(self.slots, int) or not 1 <= self.slots <= MAX_SLOTS:
            raise bad(f"slots must be a whole number from 1 to {MAX_SLOTS}")
        for key in ("workdir", "setup", "key_file", "known_hosts"):
            value = getattr(self, key)
            if value and not PATH_RE.match(value):
                raise bad(f"{key} {value!r} must be a plain path")
        if not OCEAN_RE.match(self.ocean or ""):
            raise bad(f"ocean {self.ocean!r} must be a command name or a plain path")

    def target(self) -> sshlink.Target:
        return sshlink.Target(
            host=self.host, user=self.user, port=int(self.port),
            key_file=self.key_file, known_hosts=self.known_hosts,
            trust_on_first_use=bool(self.trust_on_first_use))

    def where(self) -> str:
        if self.route == "primary":
            return "the design server"
        dest = f"{self.user}@{self.host}" if self.user else self.host
        return f"{dest} via the design server" if self.route == "via_primary" else dest

    def as_dict(self) -> dict:
        return asdict(self)


def load_hosts(raw: list) -> tuple[list[Host], list[str]]:
    """Hosts from config. A bad entry is reported, never dropped silently."""
    hosts: list[Host] = []
    problems: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        try:
            host = Host.from_dict(item)
        except (FarmError, TypeError) as exc:
            problems.append(str(exc))
            continue
        if host.name in seen:
            problems.append(f"host name {host.name!r} is used twice; the second is ignored")
            continue
        seen.add(host.name)
        hosts.append(host)
    return hosts, problems


# ------------------------------------------------------------ the commands
def wrap(host: Host, script: str) -> str:
    """The command that runs *script* (sh syntax) on *host*, as one line.

    Always ``sh -c``, because a design account's login shell is as likely to
    be tcsh as bash and none of this is written for csh. For a host behind
    the design server, the whole thing becomes the argument of an ``ssh`` run
    there, with BatchMode on so a missing key fails rather than prompting.
    """
    command = "sh -c " + shlex.quote(script)
    if host.route == "via_primary":
        return shlex.join(sshlink.ssh_argv(host.target(), command))
    return command


def _setup(host: Host) -> str:
    if not host.setup:
        return ""
    path = sh_path(host.setup)
    return (f"if test -r {path}; then . {path} >/dev/null 2>&1; "
            f"else echo '{MARK} setup unreadable'; fi; ")


def probe_script(host: Host, nonce_path: str, ack_path: str, ack: str) -> str:
    """What a host runs to say what it has: one AGFARM line per fact.

    Reads the nonce the design server wrote (proves this host sees the
    directory) and writes an acknowledgement back (proves it can write
    there, which is where its results go). Nothing else is written.
    """
    ocean = sh_path(host.ocean)
    return (
        _setup(host)
        + f"printf '{MARK} hostname '; hostname; "
        + f"printf '{MARK} ocean '; command -v {ocean} || echo none; "
        + f"printf '{MARK} cores '; nproc 2>/dev/null || echo 0; "
        + f"printf '{MARK} load '; cat /proc/loadavg 2>/dev/null || echo unknown; "
        + f"printf '{MARK} nonce '; cat {sh_path(nonce_path)} 2>/dev/null || echo none; "
        + f"printf '%s\\n' {shlex.quote(ack)} > {sh_path(ack_path)} 2>/dev/null "
        + f"&& echo '{MARK} wrote ok' || echo '{MARK} wrote failed'"
    )


def launch_script(host: Host, *, workdir: str, script: str, log: str) -> str:
    """Start one shard detached, its whole output in its log.

    The log is opened before anything else runs, so a missing workdir or an
    unreadable setup file is in the log rather than lost. The log always
    ends with AG_OCEAN_DONE once the simulator has exited, as a run started
    with run_ocean does, so check_log reads it the same way.
    """
    inner = (
        f"exec >{sh_path(log)} 2>&1; "
        f"echo '{MARK} running on' `hostname`; "
        f"cd {sh_path(workdir)} && {_setup(host)}"
        f"{sh_path(host.ocean)} -nograph -replay {sh_path(script)}; "
        "echo AG_OCEAN_DONE"
    )
    return f"( {inner} ) </dev/null >/dev/null 2>&1 &"


# ------------------------------------------------------------- the probes
@dataclass
class HostState:
    """What a probe found on one host, as a stack of what it can do."""

    host: Host
    stack: Stack = field(default_factory=Stack)
    hostname: str = ""
    ocean_path: str = ""
    cores: int = 0
    load: float | None = None
    problems: list[str] = field(default_factory=list)
    probed_at: float = 0.0

    @property
    def usable(self) -> bool:
        return (not self.problems and bool(self.ocean_path)
                and all(self.stack.choose(c) is not None for c in (EXEC, READ, WRITE)))

    @property
    def slots(self) -> int:
        """The designer's slots, never more than the cores the host has."""
        return min(self.host.slots, self.cores) if self.cores else self.host.slots

    @property
    def busy(self) -> float:
        """Load per core, for preferring the quieter machines. Unknown is busy."""
        if self.load is None or not self.cores:
            return float("inf")
        return self.load / self.cores

    def as_dict(self) -> dict:
        out = {
            "name": self.host.name, "where": self.host.where(),
            "route": self.host.route, "usable": self.usable,
            "slots": self.slots, "hostname": self.hostname,
            "ocean": self.ocean_path or "not found",
            "cores": self.cores or "unknown",
            "load_1min": self.load if self.load is not None else "unknown",
            "transports": self.stack.report()["transports"],
        }
        if self.problems:
            out["problems"] = self.problems
        if self.host.slots > self.slots:
            out["note"] = (f"{self.host.slots} slots asked for, {self.cores} cores "
                           f"here, so {self.slots} at most")
        return out


def parse_probe(host: Host, text: str, *, ran: bool, nonce: str,
                ack_seen: bool, how: str) -> HostState:
    """Turn a probe's output into a host's stack and its problems."""
    state = HostState(host, probed_at=time.time())
    facts: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith(MARK + " "):
            key, _, value = line[len(MARK) + 1:].partition(" ")
            facts.setdefault(key, value.strip())

    route_ok = ran and "hostname" in facts
    state.stack.replace(Probe(
        host.route, route_ok, frozenset({EXEC}) if route_ok else frozenset(),
        rank=10, note=how if route_ok else (
            f"{how}: the command did not run" + (f" ({text.strip()[:160]})" if text.strip() else ""))))
    if not route_ok:
        state.problems.append(f"could not run a command on {host.where()}")
        return state

    state.hostname = facts.get("hostname", "")
    ocean = facts.get("ocean", "none")
    state.ocean_path = "" if ocean in ("", "none") else ocean
    if not state.ocean_path:
        state.problems.append(
            f"{host.ocean!r} is not on PATH there"
            + (" (and the setup file could not be read)" if "setup" in facts else "")
            + ". Give the full path as ocean, or a setup file that puts it on PATH")
    elif "setup" in facts:
        state.problems.append(f"the setup file {host.setup!r} could not be read there")
    try:
        state.cores = int(facts.get("cores", "0"))
    except ValueError:
        state.cores = 0
    try:
        state.load = float(facts.get("load", "").split()[0])
    except (ValueError, IndexError):
        state.load = None

    seen = facts.get("nonce", "") == nonce
    wrote = facts.get("wrote") == "ok" and ack_seen
    shared = seen and wrote
    state.stack.replace(Probe(
        "shared_dir", shared, frozenset({READ, WRITE}) if shared else frozenset(),
        rank=10, note=("the simulation directory is shared both ways" if shared else
                       "reads the design server's file" if seen else
                       "does not see the design server's simulation directory")))
    if not seen:
        state.problems.append(
            "it does not see the file the design server just wrote, so it does "
            "not share the simulation directory. Its scripts and results would "
            "be on a different disk")
    elif not wrote:
        state.problems.append(
            "it reads the simulation directory but what it writes there does not "
            "reach the design server, so its results could not be read back")
    return state


def nonce() -> str:
    return secrets.token_hex(12)


# ---------------------------------------------------------------- the budget
@dataclass
class Budget:
    parallel: int
    limits: dict[str, int]
    licence: dict
    reason: str

    def as_dict(self) -> dict:
        return {"parallel": self.parallel, "limits": self.limits,
                "licence": self.licence, "reason": self.reason}


def budget(*, free: int, leave_free: int, slots: int, max_parallel: int,
           runs: int, tokens_per_run: int = 1, source: str = "") -> Budget:
    """How many runs may go at once, and which limit decided it.

    The licence limit comes first and is the one never relaxed: what is free
    less what is left for everybody else, in whole runs.
    """
    tokens_per_run = max(1, int(tokens_per_run))
    usable = max(0, free - max(0, leave_free))
    limits = {
        "licences": usable // tokens_per_run,
        "host_slots": max(0, slots),
        "max_parallel": max(0, max_parallel),
        "runs": max(0, runs),
    }
    parallel = min(limits.values())
    binding = min(limits, key=lambda k: (limits[k], list(limits).index(k)))
    licence = {"free": free, "left_for_others": leave_free,
               "tokens_per_run": tokens_per_run, "source": source}
    if parallel < 1:
        if limits["licences"] < 1:
            reason = (f"{free} licence(s) free and {leave_free} left for others: "
                      "nothing to spend. Wait, or run serially with pvt_script "
                      "and run_ocean")
        else:
            reason = f"nothing can run: {binding} allows 0"
    else:
        reason = f"{parallel} at once, limited by {binding.replace('_', ' ')}"
    return Budget(parallel, limits, licence, reason)


# -------------------------------------------------------------- the planning
@dataclass
class Shard:
    index: int
    host: str
    runs: list[str]
    script: str
    table: str
    log: str
    results_dir: str
    state: str = "planned"          # planned | launched
    launched_at: float = 0.0
    command: str = ""
    #: Monte Carlo: the first global iteration of this shard's block.
    first: int = 0

    def as_dict(self) -> dict:
        out = {"shard": self.index, "host": self.host, "runs": self.runs,
               "script": self.script, "table": self.table, "log": self.log,
               "state": self.state}
        if self.first:
            out["iterations"] = f"{self.first}..{self.first + len(self.runs) - 1}"
            out["runs"] = len(self.runs)
        if self.command:
            out["command"] = self.command
        return out


@dataclass
class Plan:
    id: str
    label: str
    bench: str
    dir: str
    runs: list[str]
    shards: list[Shard]
    budget: Budget
    hosts: dict[str, Host]
    created: float = field(default_factory=time.time)
    #: Licences as stated by the designer rather than read from lmstat.
    stated: bool = False
    #: The licence feature re-read before each launch.
    feature: str = ""
    tokens_per_run: int = 1
    #: "pvt" (corners) or "mc" (Monte Carlo iterations).
    kind: str = "pvt"
    variation: str = ""

    def shard(self, index: int) -> Shard:
        return self.shards[index]

    def pending(self) -> list[Shard]:
        return [s for s in self.shards if s.state == "planned"]

    def as_dict(self) -> dict:
        per_host: dict[str, int] = {}
        for s in self.shards:
            per_host[s.host] = per_host.get(s.host, 0) + len(s.runs)
        return {"plan": self.id, "kind": self.kind, "label": self.label, "bench": self.bench,
                "dir": self.dir, "runs": len(self.runs),
                "shards": [s.as_dict() for s in self.shards],
                "runs_per_host": per_host, "budget": self.budget.as_dict()}


def slot_order(states: list[HostState]) -> list[str]:
    """Host names, one per slot, interleaved and quietest machine first.

    Interleaving means a two-shard plan lands on two machines rather than
    twice on the first one, which is the point of having several.
    """
    ranked = sorted((s for s in states if s.usable), key=lambda s: (s.busy, s.host.name))
    out: list[str] = []
    depth = 0
    while True:
        added = [s.host.name for s in ranked if s.slots > depth]
        if not added:
            return out
        out += added
        depth += 1


def split(runs: list[Run], states: list[HostState], parallel: int, *,
          base: str, label: str, plan_id: str) -> list[tuple[Shard, list[Run]]]:
    """Divide the runs into *parallel* shards, one per slot.

    Runs are dealt round-robin rather than in blocks: expand_pvt lists every
    run of the slow process corner together, and a block split would give one
    shard all of them and leave the rest waiting on it.
    """
    order = slot_order(states)[:parallel]
    if not order:
        raise FarmError("no usable host: run farm_hosts(probe=true) to see why")
    groups: list[list[Run]] = [[] for _ in order]
    for i, run in enumerate(runs):
        groups[i % len(order)].append(run)
    out = []
    folder = f"{base}/{label}-{plan_id}"
    for i, (host, group) in enumerate(zip(order, groups)):
        if not group:
            continue
        stem = f"{folder}/s{i}"
        out.append((Shard(i, host, [r.label for r in group], f"{stem}.ocn",
                          f"{stem}.txt", f"{stem}.log", f"{stem}.d"), group))
    return out


def mc_label(iteration: int) -> str:
    """The run label a Monte Carlo row carries (ROW run=mc<iteration>)."""
    return f"mc{iteration}"


def split_iterations(total: int, states: list[HostState], parallel: int, *,
                     base: str, label: str, plan_id: str) -> list[Shard]:
    """Divide iterations 1..total into contiguous blocks, one per slot.

    Contiguous, because a shard runs a block of one sampling sequence
    (?startIter first, ?numIters n). Blocks differ in size by at most one.
    """
    total = int(total)
    if total < 2:
        raise FarmError("a Monte Carlo run needs at least 2 iterations")
    order = slot_order(states)[:max(1, min(parallel, total))]
    if not order:
        raise FarmError("no usable host: run farm_hosts(probe=true) to see why")
    size, extra = divmod(total, len(order))
    folder = f"{base}/{label}-{plan_id}"
    shards, first = [], 1
    for i, host in enumerate(order):
        n = size + (1 if i < extra else 0)
        stem = f"{folder}/s{i}"
        shards.append(Shard(i, host, [mc_label(k) for k in range(first, first + n)],
                            f"{stem}.ocn", f"{stem}.txt", f"{stem}.log", f"{stem}.d",
                            first=first))
        first += n
    return shards


def duplicated_samples(plan: Plan, merged: SimTable, *, digits: int = 6) -> list[str]:
    """Shards whose samples repeat another shard's: the seeds were not honoured.

    Each usable row is reduced to its measured values at the precision the
    table carries. Two different iterations can coincide by chance on a
    clamped or discrete measure, so a pair of shards is called duplicated
    only when a substantial part of one repeats the other: at least 3 rows
    and at least a tenth of the smaller shard. That is the signature of the
    failure this guards against, a shard sampling the same points again.
    """
    rows_by_shard: dict[str, list[tuple]] = {}
    for row in merged.rows:
        if not row.ok or not row.metrics:
            continue
        values = tuple(sorted((k, None if v is None else float(f"{v:.{digits}g}"))
                              for k, v in row.metrics.items()))
        if all(v is None for _k, v in values):
            continue
        rows_by_shard.setdefault(row.extra.get("shard", "?"), []).append(values)
    found = []
    names = sorted(rows_by_shard)
    for i, a in enumerate(names):
        seen_a = set(rows_by_shard[a])
        for b in names[i + 1:]:
            common = sum(1 for v in rows_by_shard[b] if v in seen_a)
            smaller = min(len(rows_by_shard[a]), len(rows_by_shard[b]))
            if common >= 3 and common * 10 >= smaller:
                found.append(f"shards {a} and {b} produced {common} identical sample(s); "
                             "the split did not give them different points, so the "
                             "merged iterations are not independent and no yield is quoted")
    return found


# ---------------------------------------------------------------- collation
def collate(plan: Plan, tables: dict[int, SimTable | None],
            read_over: dict[int, str]) -> SimTable:
    """One table from every shard's, each row naming its host.

    A planned run that no shard reported is added as status=missing, so the
    corner summary counts it as not completed rather than not existing. A row
    a shard was not given, or the same run twice, is dropped and said.
    """
    merged = SimTable(kind="runs", expected_rows=len(plan.runs), complete=True)
    by_run: dict[str, SimRow] = {}
    for shard in plan.shards:
        tag = f"shard {shard.index} on {shard.host}"
        table = tables.get(shard.index)
        if table is None:
            merged.complete = False
            if shard.state != "launched":
                merged.problems.append(f"{tag}: not launched yet")
            else:
                merged.problems.append(f"{tag}: no results table to read")
            continue
        merged.bench = merged.bench or table.bench
        if table.bench and merged.bench and table.bench != merged.bench:
            merged.problems.append(f"{tag}: table is for {table.bench}, not {merged.bench}")
            merged.complete = False
            continue
        for name, source in table.supplies.items():
            merged.supplies.setdefault(name, source)
        for name in table.tags:
            if name not in merged.tags:
                merged.tags.append(name)
        merged.complete = merged.complete and table.complete
        merged.problems += [f"{tag}: {p}" for p in table.problems]
        allowed = set(shard.runs)
        for row in table.rows:
            if row.run not in allowed:
                merged.problems.append(f"{tag}: reported {row.run}, which it was not given; ignored")
                continue
            if row.run in by_run:
                merged.problems.append(f"{tag}: reported {row.run} twice; the first is kept")
                continue
            row.extra["host"] = shard.host
            row.extra["shard"] = str(shard.index)
            row.extra["read_over"] = read_over.get(shard.index, "")
            by_run[row.run] = row
    host_of = {run: s.host for s in plan.shards for run in s.runs}
    missing = [run for run in plan.runs if run not in by_run]
    for run in plan.runs:
        if run in by_run:
            merged.rows.append(by_run[run])
        else:
            merged.rows.append(SimRow(run=run, status="missing",
                                      extra={"host": host_of.get(run, "")}))
    if missing:
        merged.complete = False
        merged.problems.append(
            f"{len(missing)} of {len(plan.runs)} planned run(s) have no result: "
            f"{', '.join(missing[:10])}. They are not passes")
    return merged


def per_host(table: SimTable) -> dict[str, dict]:
    """How each machine did, so a host that fails every run stands out."""
    out: dict[str, dict] = {}
    for row in table.rows:
        entry = out.setdefault(row.extra.get("host", "?"), {"ok": 0, "not_ok": []})
        if row.ok:
            entry["ok"] += 1
        else:
            entry["not_ok"].append(f"{row.run} ({row.status})")
    return out


# ------------------------------------------------------------- execution
def run_on(session, host: Host, script: str, *, timeout_s: float = 60.0):
    """Run an sh script on a host over its route. The one side effect here.

    Commands are built here from the inventory the designer wrote, never
    taken from the agent, and the tool that calls this has already asked for
    confirmation where it changes anything; so the shell's confirm rule is
    satisfied explicitly rather than skipped. Every other guard (stop flag,
    forbidden text, the PDK boundary) applies on every route; the desktop
    rate limit applies where a route types onto the VNC desktop.
    """
    command = wrap(host, script)
    if host.route == "ssh":
        link = sshlink.SshLink(session.cfg, session.guard, target=host.target())
        try:
            return link.run(command, timeout_s=timeout_s), f"ssh to {host.where()}"
        finally:
            link.close()
    result = session.run_command(command, confirm=True, timeout_s=timeout_s)
    how = "the design server's own shell" if host.route == "primary" else (
        f"ssh from the design server to {host.where().split(' ')[0]}")
    return result, how
