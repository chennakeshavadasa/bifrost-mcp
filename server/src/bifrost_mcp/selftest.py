"""Self-validation of the SKILL layer against the Virtuoso that is running.

agent.il is written against Cadence's SKILL API, and that API moves: functions
come and go between releases, and the documented arguments of a few have
changed. Nothing about a new release says which. So Bifrost checks for itself,
and keeps the answer per release, in three layers:

1. Defined. One batched call asks the running Virtuoso whether each function
   agent.il calls is defined (fboundp, or an autoload property). The SKILL
   Finder installed with that release settles the ones that are not defined
   yet: documented means it loads on demand; not documented means it is gone.
2. Documented arguments. Each function's syntax line from the Finder is
   compared with the number of arguments agent.il passes at every call site.
   A disagreement is a warning, not a verdict: the Finder's syntax lines are
   written for people and are read here by a heuristic.
3. Behaviour (opt-in, scratch library only). The writing procedures run end
   to end on a two-device cell: build it from a manifest with pins and a
   symbol, read it back, set a parameter and read that back, copy the cell and
   read the copy back, check and save, read its symbol, views, properties and
   hierarchy.

The result is a compatibility record for that release, saved in the config.
The gate (Ciw.run) refuses a call to a procedure the record marks broken
before anything is typed, with the reason and what to do instead, and
copy_cell rebuilds a copy from a manifest when dbCopyCellView cannot make
one. A procedure is marked broken only on strong evidence: a function that is
neither defined nor documented on this release, or a behaviour check that
failed with this same agent.il.

Everything in this module is pure: agent.il text in, dependency maps out;
call results in, a record out. server.py runs the calls.
"""

from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, field
from functools import lru_cache

from .errors import VVError

#: Forms written like calls in SKILL's C-style syntax that are not calls of a
#: function the release has to supply.
SYNTAX = frozenset(["let", "prog", "if", "when", "unless", "cond", "case", "caseq", "foreach", "for", "forall", "exists", "setof", "while", "progn", "procedure", "defun", "lambda", "setq", "return", "and", "or", "quote", "declare", "errset", "unwindProtect", "then", "else", "nil", "t"])

#: A call: a name immediately followed by "(". Not after ~> or -> (a property
#: read), "." (a number or a file name), "?" (a keyword) or "@" (@optional).
CALL_RE = re.compile(r"(?<![\w~>.?@])([A-Za-z_][A-Za-z0-9_]*)\(")
PROC_RE = re.compile(r"\bprocedure\(\s*([A-Za-z_][A-Za-z0-9_]*)\(")
GUARD_RE = re.compile(r"\bfboundp\(\s*'([A-Za-z_][A-Za-z0-9_]*)\s*\)")
STRING_RE = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"')

#: Functions that take other functions' names as strings, so a dependency
#: hides in a string literal: schViewToView("..." "schSchemToPinList" ...).
TAKES_FUNCTION_NAMES = frozenset({"schViewToView"})

#: The pseudo-procedure for code that runs while agent.il loads.
LOAD = "<load>"

#: Tokens that join their neighbours into one argument, so a call site that
#: uses them with spaces round them cannot be counted by splitting on spaces.
OPERATORS = frozenset(["+", "-", "*", "/", "**", "==", "!=", "<", ">", "<=", ">=", "&&", "||", "=", ":", "->", "~>", "<>", "++", "--"])

#: Which procedure each behaviour check exercises. The gate marks these broken
#: when their check fails; anything unlisted is "not probed".
PROBES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("version", ("ag_version_info",), "read the release, user and directory"),
    ("libraries", ("ag_listLibs",), "list the libraries; the scratch one and analogLib are there"),
    ("build", ("ag_makeCell", "ag_buildCell", "ag_cellNum", "ag_cellLoc"),
     "build a resistor and a capacitor from a manifest, with three pins and a symbol"),
    ("read", ("ag_getSch", "ag_instParams", "ag_instConns"),
     "read the cell back and compare it with the manifest, terminal by terminal"),
    ("instance", ("ag_getInst",), "read every parameter of one instance"),
    ("set_param", ("ag_setParam",), "set a parameter, run its callback, read it back"),
    ("copy", ("ag_copyCell",), "copy the cell and read the copy back"),
    ("check", ("ag_check",), "run schCheck"),
    ("save", ("ag_checkAndSave",), "check and save"),
    ("symbol", ("ag_getSymbol",), "read the generated symbol's pins"),
    ("views", ("ag_listViews",), "list the cell's views"),
    ("cells", ("ag_listCells",), "find the cell in the scratch library"),
    ("properties", ("ag_getProps",), "read the cellview's properties"),
    ("hierarchy", ("ag_getHier", "ag_hierWalk"), "walk the cell's hierarchy"),
    ("file", ("ag_cat",), "read agent.il's own first lines back"),
    ("batch", ("ag_rqMany", "ag_join"),
     "evaluate three expressions in one call, an answer each and an error kept to its "
     "call; refuse a batch whose checksum is wrong, running none of it"),
    ("mirror", ("ag_schSync", "ag_instSync", "ag_mirrorCheck", "ag_instLines"),
     "check the cell and one instance against copies kept for a test session, reading each"),
    ("stamp", ("ag_viewStamp", "ag_viewFiles", "ag_cvOpenNow", "ag_markSaved", "ag_stampInfo",
               "ag_stampSelfTest"),
     "the change stamp: off while a change is unsaved, answers once the files settle, "
     "and ends at a saved change"),
    ("transaction", ("ag_txCommit", "ag_txPlan", "ag_txAssign", "ag_txRead", "ag_txRow",
                     "ag_txUndo", "ag_sameValue", "ag_siNumber"),
     "read values as the laptop does; commit two values in one call, in two parts; refuse "
     "a plan made against another value; put every value back when one is not taken; "
     "and put them back as they began"),
)

#: What to do instead when a procedure is refused.
WORKAROUNDS = {
    "ag_copyCell": "copy_cell rebuilds the copy from a manifest instead "
                   "(manifest_from_schematic, then build_schematic); it does this by itself",
    "ag_makeCell": "build the cell by hand in Virtuoso, or copy an existing cell with copy_cell",
    "ag_makeBench": "build the testbench by hand in Virtuoso from plan_testbench's plan",
    "ag_setParam": "set the value in Virtuoso's Edit Object Properties form, then confirm it "
                   "with get_instance",
    "ag_checkAndSave": "check and save from the schematic editor's menu",
    "ag_schSync": "nothing to do: reads go straight to ag_getSch, the mirror turned off",
    "ag_instSync": "nothing to do: get_instance reads ag_getInst directly",
    "ag_viewStamp": "nothing to do: every mirror check reads the cell instead",
    "ag_txCommit": "nothing to do: tx_commit sets and re-reads one change at a time instead",
    "ag_txPlan": "nothing to do: tx_commit sets and re-reads one change at a time instead",
    "ag_rqMany": "nothing to do: skill_batch types its calls one at a time instead",
    "ag_join": "nothing to do: skill_batch types its calls one at a time instead",
}
DEFAULT_WORKAROUND = ("do this step by hand in Virtuoso; after a Virtuoso or Bifrost update, "
                      "run skill_selftest again")


class SkillUnsupported(VVError):
    code = "skill_unsupported"
    hint = ("skill_compat() shows the record behind this. After a Virtuoso or Bifrost update "
            "run skill_selftest again; safety.skill_gate=false lets the call through to try it.")


# ------------------------------------------------------------- the source
def blank(source: str) -> str:
    """The source with string contents and comments turned to spaces.

    Same length and the same line breaks, so a position in the result is the
    same position in the source.
    """
    out: list[str] = []
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if c == '"':
            out.append('"')
            i += 1
            while i < n and source[i] != '"':
                if source[i] == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                    continue
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append('"')
                i += 1
        elif c == ";":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out.extend("\n" if ch == "\n" else " " for ch in source[i:end])
            i = end
        else:
            out.append(c)
            i += 1
    return "".join(out)


def closing(text: str, open_at: int) -> int:
    """Where the parenthesis opened at open_at closes (len(text) if never)."""
    depth = 0
    for j in range(open_at, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return j
    return len(text)


def split_args(body: str) -> tuple[int, tuple[str, ...]] | None:
    """Count a call's arguments: (positional, keyword names), or None if unsure.

    body is the text between the call's parentheses, strings already blanked.
    SKILL separates arguments with spaces, so the top-level words are the
    arguments, until an infix operator stands between them (a + b is one
    argument, not three): then the count is not attempted.
    """
    words: list[str] = []
    cur, depth, i = "", 0, 0
    while i < len(body):
        c = body[i]
        if c == '"':
            end = body.find('"', i + 1)
            end = len(body) - 1 if end < 0 else end
            cur += body[i:end + 1]
            i = end + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if depth == 0 and c.isspace():
            if cur:
                words.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    if cur:
        words.append(cur)
    keywords: list[str] = []
    positional = 0
    i = 0
    while i < len(words):
        w = words[i]
        if w in OPERATORS or w[0] in "+-*/=<>&|:" or w[-1] in "+-*/=<>&|:":
            return None
        if w.startswith("?"):
            keywords.append(w[1:])
            i += 2
            continue
        positional += 1
        i += 1
    return positional, tuple(keywords)


@dataclass(frozen=True)
class CallSite:
    function: str
    procedure: str
    line: int
    args: int | None              # positional arguments; None when not countable
    keywords: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {"procedure": self.procedure, "line": self.line, "args": self.args,
                **({"keywords": list(self.keywords)} if self.keywords else {})}


@dataclass
class Dependencies:
    """What agent.il needs from Virtuoso, and which procedure needs what."""

    procedures: set[str] = field(default_factory=set)
    #: Every name each procedure calls directly: its own procedures and
    #: Virtuoso's functions alike. Code outside any procedure is LOAD.
    calls: dict[str, set[str]] = field(default_factory=dict)
    #: Functions a procedure calls only after checking fboundp: it copes
    #: without them, so their absence does not break it.
    optional: dict[str, set[str]] = field(default_factory=dict)
    sites: list[CallSite] = field(default_factory=list)

    @property
    def external(self) -> set[str]:
        """Every function agent.il needs the release to supply."""
        names = {f for fs in self.calls.values() for f in fs}
        names |= {f for fs in self.optional.values() for f in fs}
        return names - self.procedures

    def reaches(self, proc: str) -> set[str]:
        """The external functions proc needs, directly or through other procedures."""
        return self._reach().get(proc, set())

    def inner(self, proc: str) -> set[str]:
        """proc and every procedure of agent.il it calls, directly or not."""
        seen, todo = {proc}, [proc]
        while todo:
            for name in self.calls.get(todo.pop(), set()):
                if name in self.procedures and name not in seen:
                    seen.add(name)
                    todo.append(name)
        return seen

    def users(self, function: str) -> set[str]:
        """The procedures (and LOAD) that need function, directly or not."""
        return {p for p, fs in self._reach().items() if function in fs}

    def _reach(self) -> dict[str, set[str]]:
        cache = getattr(self, "_reach_cache", None)
        if cache is not None:
            return cache
        memo: dict[str, set[str]] = {}

        def walk(p: str, seen: frozenset) -> set[str]:
            if p in memo:
                return memo[p]
            out: set[str] = set()
            for name in self.calls.get(p, set()):
                if name in self.procedures:
                    if name not in seen:
                        out |= walk(name, seen | {name})
                elif name not in self.optional.get(p, set()):
                    out.add(name)
            memo[p] = out
            return out

        for p in list(self.calls):
            walk(p, frozenset({p}))
        self._reach_cache = memo
        return memo


def dependencies(source: str) -> Dependencies:
    """Read agent.il: its procedures, the functions each calls, every call site."""
    text = blank(source)
    deps = Dependencies()
    spans: list[tuple[str, int, int]] = []
    headers: set[int] = set()
    for m in PROC_RE.finditer(text):
        name = m.group(1)
        spans.append((name, m.start(), closing(text, text.index("(", m.start()))))
        headers.add(m.start(1))
        deps.procedures.add(name)

    def owner(pos: int) -> str:
        best, best_start = LOAD, -1
        for name, start, end in spans:
            if start <= pos <= end and start > best_start:
                best, best_start = name, start
        return best

    for name, start, end in spans:
        for g in GUARD_RE.finditer(text, start, end):
            if owner(g.start()) == name:
                deps.optional.setdefault(name, set()).add(g.group(1))

    for m in CALL_RE.finditer(text):
        name = m.group(1)
        if name in SYNTAX or m.start(1) in headers:
            continue
        proc = owner(m.start())
        deps.calls.setdefault(proc, set()).add(name)
        if name in deps.procedures:
            continue
        open_at = m.end() - 1
        counted = split_args(text[open_at + 1:closing(text, open_at)])
        deps.sites.append(CallSite(
            name, proc, text.count("\n", 0, m.start()) + 1,
            None if counted is None else counted[0], () if counted is None else counted[1]))
        if name in TAKES_FUNCTION_NAMES:
            # The function names this one is given, as strings, in the source.
            inside = source[open_at:closing(text, open_at)]
            for s in STRING_RE.finditer(inside):
                word = s.group(1)
                if any(ch.isupper() for ch in word):
                    deps.calls[proc].add(word)
    return deps


def source_hash(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]


@lru_cache(maxsize=4)
def _cached(source: str) -> Dependencies:
    return dependencies(source)


def agent_dependencies() -> tuple[Dependencies, str, str]:
    """agent.il as this package ships it: its dependencies, hash and version."""
    from . import assets
    source = assets.read_asset("agent.il")
    m = re.search(r'^ag_version\s*=\s*"([^"]+)"', source, re.MULTILINE)
    return _cached(source), source_hash(source), (m.group(1) if m else "?")


def called_names(expr: str) -> set[str]:
    """Every name called in one SKILL expression, strings aside."""
    return {m.group(1) for m in CALL_RE.finditer(blank(expr))} - SYNTAX


# ------------------------------------------------------- layer 1: defined
#: Room for the names in one checked call, under ciw.MAX_EXPR_CHARS.
NAMES_PER_CALL_CHARS = 1100


def defined_exprs(names: list[str]) -> list[tuple[list[str], str]]:
    """The SKILL that asks which names are defined: (names, expression) per call.

    Each expression returns one letter per name: Y defined, A an autoload
    property is set (it loads when first called), N neither. Only core SKILL
    is used, present in every release.
    """
    out: list[tuple[list[str], str]] = []
    batch: list[str] = []
    for name in names:
        if batch and len(" ".join(batch + [name])) > NAMES_PER_CALL_CHARS:
            out.append((batch, _defined_expr(batch)))
            batch = []
        batch.append(name)
    if batch:
        out.append((batch, _defined_expr(batch)))
    return out


def _defined_expr(names: list[str]) -> str:
    return ("buildString(mapcar(lambda((n) let((s) s = stringToSymbol(n) "
            "cond((fboundp(s) \"Y\") (get(s 'autoload) \"A\") (t \"N\")))) "
            f"parseString(\"{' '.join(names)}\")) \"\")")


def parse_defined(text: str, names: list[str]) -> dict[str, str]:
    """{name: Y|A|N} from the reply, or {} when it is not one letter per name."""
    flat = re.sub(r"\s+", "", text)
    m = re.search(r'"([YAN]+)"', flat) or re.search(r"\b([YAN]+)\b", flat)
    if not m or len(m.group(1)) != len(names):
        return {}
    return dict(zip(names, m.group(1)))


# ------------------------------------------------ layer 2: the documentation
def docs_command(root: str, names: list[str]) -> str:
    """One read-only grep for the Finder entries of exactly these names."""
    from .skilldocs import finder_dir, vet_name
    pats = " ".join("-e " + shlex.quote('^[(][[:space:]]*"' + vet_name(n) + '"')
                    for n in names)
    return (f"grep -r -h -E -A2 --include='*.fnd' {pats} {shlex.quote(finder_dir(root))}"
            f" | head -n {max(40, 12 * len(names))}")


@dataclass(frozen=True)
class Arity:
    least: int
    most: int | None                    # None: no upper limit
    keywords: tuple[str, ...] = ()

    def fits(self, args: int, keywords: tuple[str, ...] = ()) -> bool:
        if args < self.least or (self.most is not None and args > self.most):
            return False
        return all(k in self.keywords for k in keywords) if self.keywords else not keywords

    def __str__(self) -> str:
        if self.most is None:
            return f"{self.least} or more"
        return str(self.least) if self.most == self.least else f"{self.least} to {self.most}"


_SYNTAX_TOKEN = re.compile(r"\[|\]|\{|\}|\(|\)|\||\.\.\.|@\w+|\?\w+|[A-Za-z_][\w.]*")


def parse_syntax(syntax: str, name: str) -> Arity | None:
    """The argument counts a Finder syntax line allows, or None if it cannot tell.

    The notation: plain words are required arguments, [ ] optional ones, { a |
    b } or a | b one argument with alternatives, ... or @rest any number more,
    ?key value a keyword argument, @optional and @key what they say.
    """
    m = re.search(r"(?<![\w])" + re.escape(name) + r"\s*\(", syntax)
    if not m:
        return None
    start = m.end() - 1
    end = closing(syntax, start)
    if end >= len(syntax):
        return None
    tokens = _SYNTAX_TOKEN.findall(syntax[start + 1:end])
    least = optional = 0
    unbounded = False
    keywords: list[str] = []
    stack: list[str] = []        # "[" optional, "{" or "(" a group of one slot
    mode = "required"            # after @optional or @key
    alternative = False          # a | was just read: the next slot is the same one
    i = 0

    def slot() -> None:
        nonlocal least, optional, alternative
        if alternative:
            alternative = False
            return
        if any(s in "{(" for s in stack):
            return              # inside a group: the group is the slot
        if "[" in stack or mode == "optional":
            optional += 1
        else:
            least += 1

    while i < len(tokens):
        tok = tokens[i]
        if tok == "[":
            stack.append("[")
        elif tok in "{(":
            if not any(s in "{(" for s in stack):
                slot()
            stack.append(tok)
        elif tok in "])}":
            want = {"]": "[", ")": "(", "}": "{"}[tok]
            if not stack or stack[-1] != want:
                return None
            stack.pop()
        elif tok == "|":
            if not any(s in "{(" for s in stack):
                alternative = True
        elif tok == "...":
            unbounded = True
        elif tok == "@rest":
            unbounded = True
            i += 1              # the name of the rest list
        elif tok == "@optional":
            mode = "optional"
        elif tok == "@key":
            mode = "key"
        elif tok.startswith("?"):
            keywords.append(tok[1:])
            if i + 1 < len(tokens) and re.match(r"[A-Za-z_]", tokens[i + 1]):
                i += 1          # its value
        elif mode == "key":
            keywords.append(tok.split("_", 1)[-1])
        else:
            slot()
        i += 1
    if stack:
        return None
    return Arity(least, None if unbounded else least + optional, tuple(keywords))


# ---------------------------------------------------------------- the record
#: A function's standing on one release.
DEFINED, AUTOLOAD, DOCUMENTED, MISSING, UNDEFINED, UNCHECKED = (
    "defined", "autoload", "documented", "missing", "undefined", "unchecked")


def function_status(letter: str | None, documented: bool, docs_read: bool) -> str:
    if letter == "Y":
        return DEFINED
    if letter == "A":
        return AUTOLOAD
    if letter == "N":
        if documented:
            return DOCUMENTED
        return MISSING if docs_read else UNDEFINED
    return UNCHECKED


def make_record(*, release: str, agent_hash: str, agent_version: str, when: str,
                deps: Dependencies, defined: dict[str, str], docs: dict[str, str] | None,
                probes: list[dict], probe_cells: list[str] | None = None) -> dict:
    """The compatibility record for one release, as saved in the config.

    docs: {function: syntax line} from the Finder, or None when the Finder
    could not be read.
    """
    functions: dict[str, dict] = {}
    for fn in sorted(deps.external):
        syntax = (docs or {}).get(fn)
        entry: dict = {"status": function_status(defined.get(fn), syntax is not None,
                                                 docs is not None)}
        if syntax is not None:
            entry["syntax"] = syntax
            arity = parse_syntax(syntax, fn)
            if arity is not None:
                entry["arity"] = str(arity)
                misfits = [s.as_dict() for s in deps.sites
                           if s.function == fn and s.args is not None
                           and not arity.fits(s.args, s.keywords)]
                if misfits:
                    entry["misfits"] = misfits
        functions[fn] = entry
    return {
        "release": release,
        "agent": {"version": agent_version, "hash": agent_hash},
        "when": when,
        "docs": "read" if docs is not None else "not found",
        "functions": functions,
        "probes": probes,
        **({"probe_cells": probe_cells} if probe_cells else {}),
    }


def assess(record: dict, deps: Dependencies, agent_hash: str) -> dict[str, dict]:
    """Each procedure's standing on the record's release.

    broken: a function it needs is missing, or its behaviour check failed
    with this agent.il. at_risk: something is not settled (a function only
    documented or not checked, an argument count the documentation disputes,
    a behaviour check made with another agent.il). works: its check passed.
    untested: everything it needs is defined, and it was not exercised.
    """
    functions = record.get("functions", {})
    current = record.get("agent", {}).get("hash") == agent_hash
    probed: dict[str, list[dict]] = {}
    for p in record.get("probes", []):
        for proc in p.get("procedures", []):
            probed.setdefault(proc, []).append(p)
    out: dict[str, dict] = {}
    for proc in sorted(deps.procedures | ({LOAD} if LOAD in deps.calls else set())):
        broken: list[str] = []
        risks: list[str] = []
        mine = deps.inner(proc)
        for fn in sorted(deps.reaches(proc)):
            status = functions.get(fn, {}).get("status", UNCHECKED)
            if status == MISSING:
                broken.append(f"calls {fn}, which this Virtuoso does not define and its "
                              "SKILL Finder does not document")
            elif status in (DOCUMENTED, AUTOLOAD):
                risks.append(f"{fn} is not loaded yet ({status})")
            elif status in (UNDEFINED, UNCHECKED):
                risks.append(f"{fn} is {status} on this release")
            for s in functions.get(fn, {}).get("misfits", []):
                if s["procedure"] in mine:
                    risks.append(f"passes {s['args']} argument(s) to {fn} at line {s['line']}; "
                                 f"the documentation allows {functions[fn].get('arity')}")
        checks = probed.get(proc, [])
        passed = [p for p in checks if p.get("ok") is True]
        for p in checks:
            if p.get("ok") is False:
                why = f"its behaviour check '{p['name']}' failed: {p.get('detail', '')}".rstrip(": ")
                (broken if current else risks).append(
                    why if current else why + " (with another agent.il)")
        if broken:
            state = "broken"
        elif passed and current:
            state = "works"
        elif risks:
            state = "at_risk"
        else:
            state = "untested"
        entry: dict = {"state": state}
        if broken:
            entry["why"] = broken
            entry["instead"] = WORKAROUNDS.get(proc, DEFAULT_WORKAROUND)
        if risks and state != "works":
            entry["risks"] = risks
        out[proc] = entry
    return out


def summary(assessment: dict[str, dict], record: dict) -> dict:
    states = [a["state"] for a in assessment.values()]
    statuses = [f.get("status") for f in record.get("functions", {}).values()]
    return {
        "procedures": {s: states.count(s) for s in ("works", "untested", "at_risk", "broken")},
        "functions": {s: statuses.count(s) for s in (DEFINED, AUTOLOAD, DOCUMENTED, MISSING,
                                                    UNDEFINED, UNCHECKED) if statuses.count(s)},
        "probes": {"passed": sum(p.get("ok") is True for p in record.get("probes", [])),
                   "failed": sum(p.get("ok") is False for p in record.get("probes", [])),
                   "skipped": sum(p.get("ok") is None for p in record.get("probes", []))},
    }


# ------------------------------------------------------------------ the gate
@dataclass
class Gate:
    """Refuses calls the compatibility record says will not work."""

    release: str
    broken: dict[str, dict] = field(default_factory=dict)     # procedure -> assessment
    missing: set[str] = field(default_factory=set)            # functions
    #: Procedures whose behaviour check passed on this release with the
    #: loaded agent.il. The mirror uses the change stamp only when
    #: ag_viewStamp is among them (mirror.stamp_needs_selftest).
    works: set[str] = field(default_factory=set)

    @classmethod
    def from_record(cls, record: dict, deps: Dependencies, agent_hash: str) -> Gate:
        found = assess(record, deps, agent_hash)
        return cls(
            record.get("release", "?"),
            {p: a for p, a in found.items() if a["state"] == "broken"},
            {f for f, e in record.get("functions", {}).items() if e.get("status") == MISSING},
            {p for p, a in found.items() if a["state"] == "works"},
        )

    def vet(self, expr: str) -> None:
        names = called_names(expr)
        if LOAD in self.broken and any(n.startswith("ag_") for n in names):
            hits = {LOAD: self.broken[LOAD]}
        else:
            hits = {n: self.broken[n] for n in sorted(names) if n in self.broken}
        gone = sorted(n for n in names if n in self.missing)
        if not hits and not gone:
            return
        lines = [f"refused before typing: on Virtuoso {self.release} this call will not work."]
        for proc, a in hits.items():
            what = "agent.il cannot load" if proc == LOAD else proc
            lines.append(f"{what}: " + "; ".join(a.get("why", [])))
            lines.append(f"  instead: {a.get('instead', DEFAULT_WORKAROUND)}")
        for fn in gone:
            lines.append(f"{fn} is not defined in this Virtuoso and its SKILL Finder does not "
                         "document it; skill_find looks for what replaced it")
        raise SkillUnsupported("\n".join(lines))


def gate_for(compat: dict, release: str | None) -> Gate | None:
    """The gate for this release from the saved records, or None if none."""
    record = (compat or {}).get(release or "")
    if not record:
        return None
    deps, agent_hash, _ = agent_dependencies()
    return Gate.from_record(record, deps, agent_hash)


def release_from(lines: list[str]) -> str | None:
    """The release string from ag_version_info's VERSION line."""
    for line in lines:
        m = re.match(r"\s*VERSION\s+(.*)$", line)
        if m:
            value = re.sub(r"\s+", " ", m.group(1).strip().strip('"')).strip()
            if value and value != "nil":
                return value[:200]
    return None


# ------------------------------------------------- layer 3: the probe cells
def probe_manifest(lib: str, cell: str) -> dict:
    """A cell every Virtuoso can build: analogLib's resistor and capacitor."""
    return {
        "lib": lib, "cell": cell, "symbol": True,
        "instances": [
            {"name": "R0", "lib": "analogLib", "cell": "res", "params": {"r": "1k"}},
            {"name": "C0", "lib": "analogLib", "cell": "cap", "params": {"c": "1p"}},
        ],
        "nets": {"in": ["R0.PLUS"], "out": ["R0.MINUS", "C0.PLUS"], "vss": ["C0.MINUS"]},
        "pins": [{"net": "in", "direction": "input"},
                 {"net": "out", "direction": "output"},
                 {"net": "vss", "direction": "inputOutput"}],
    }


def same_circuit(want, got) -> list[str]:
    """Every difference between two schematics read back: masters, nets, values, pins."""
    from .verify import compare
    problems: list[str] = []
    for name, a in sorted(want.devices.items()):
        b = got.devices.get(name)
        if b is None:
            problems.append(f"{name} is missing")
            continue
        if a.master != b.master:
            problems.append(f"{name} is {b.master}, not {a.master}")
        for term, net in sorted(a.conns.items()):
            if b.conns.get(term, "").rstrip("!") != net.rstrip("!"):
                problems.append(f"{name}.{term} is on {b.conns.get(term)}, not {net}")
        for key, value in sorted(a.params.items()):
            if compare(value, b.params.get(key)).status not in ("verified", "normalised"):
                problems.append(f"{name}.{key} is {b.params.get(key)}, not {value}")
    extra = sorted(set(got.devices) - set(want.devices))
    if extra:
        problems.append(f"instances that should not be there: {extra}")
    if got.pins != want.pins:
        problems.append(f"pins are {got.pins}, not {want.pins}")
    return problems


def probe_result(name: str, ok: bool | None, detail: str = "") -> dict:
    procs, what = next((p, w) for n, p, w in PROBES if n == name)
    out = {"name": name, "procedures": list(procs), "what": what, "ok": ok}
    if detail:
        out["detail"] = detail[:300]
    return out
