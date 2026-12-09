"""The self-validating SKILL layer: what agent.il needs, what a release has, the gate.

A real Virtuoso is not here, so each layer is tested at its seams: the
dependency map on the real agent.il, the syntax reader on lines written the
way the SKILL Finder writes them, the SKILL it sends checked for balance and
length, the gate inside a real Ciw talking to the fake Virtuoso, and the tools
with the session's calls replaced.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from bifrost_mcp import selftest as st
from bifrost_mcp import shell, skillcheck
from bifrost_mcp.ciw import MAX_EXPR_CHARS, SkillResult
from bifrost_mcp.config import Config
from bifrost_mcp.errors import SkillError
from bifrost_mcp.guard import Guard
from fake_ciw import (
    TX_COMMITTED_FMT,
    TX_MIXED,
    TX_REFUSED_FMT,
    TX_ROLLEDBACK_FMT,
    TX_ROW_FMT,
    TX_STALE_FMT,
    skill_same_value,
)
from test_ciw import build

AGENT_IL = (Path(__file__).resolve().parent.parent / "skill" / "agent.il").read_text()


@pytest.fixture(scope="module")
def deps() -> st.Dependencies:
    return st.dependencies(AGENT_IL)


# ------------------------------------------------------------ the dependency map
def test_every_procedure_is_found(deps) -> None:
    assert len(deps.procedures) == len(re.findall(r"^\s*procedure\(", AGENT_IL, re.MULTILINE))
    assert "ag_hierWalk" in deps.procedures          # nested inside ag_getHier


def test_a_function_maps_to_the_procedures_that_need_it(deps) -> None:
    assert deps.users("dbCopyCellView") == {"ag_copyCell"}
    assert {"ag_makeCell", "ag_buildCell"} <= deps.users("schCreatePin")
    assert "ag_version_info" in deps.users("getVersion")
    # Needed while agent.il loads, outside any procedure.
    assert st.LOAD in deps.users("simplifyFilename")


def test_function_names_passed_as_strings_are_dependencies_too(deps) -> None:
    for name in ("schSchemToPinList", "schPinListToSymbol"):
        assert name in deps.external
        assert "ag_makeCell" in deps.users(name)
    assert "schematic" not in deps.external and "symbol" not in deps.external


def test_agent_il_procedures_and_syntax_are_not_external(deps) -> None:
    assert not {n for n in deps.external if n.startswith("ag_")}
    assert not deps.external & st.SYNTAX
    assert {"dbOpenCellViewByType", "schCheck", "cdfGetInstCDF"} <= deps.external


def test_call_sites_are_counted_where_they_can_be(deps) -> None:
    def counts(fn):
        return {s.args for s in deps.sites if s.function == fn}
    assert counts("dbCopyCellView") == {4}
    assert counts("schViewToView") == {8}
    assert counts("dbOpenCellViewByType") == {5}
    uncounted = [s for s in deps.sites if s.args is None]
    assert len(uncounted) < len(deps.sites) // 50   # infix arithmetic, a handful


def test_every_probed_procedure_exists_and_every_probe_is_named_once(deps) -> None:
    names = [name for name, _, _ in st.PROBES]
    assert len(names) == len(set(names))
    for _, procs, _ in st.PROBES:
        assert set(procs) <= deps.procedures


def test_strings_comments_guards_and_nesting_in_a_small_source() -> None:
    src = '''
x = simplifyFilename("~")            ; loadTime() in a comment is not a call
procedure( ag_a(v)
  ;; oldWay(v) in a comment
  if( fboundp('newWay) then newWay(v) else oldWay(v "a(b c)" 2)))
procedure( ag_b()
  procedure( ag_inner() deepCall(1))
  ag_inner()
  ag_a(sprintf(nil "%d" 1 + 2)))
'''
    d = st.dependencies(src)
    assert d.procedures == {"ag_a", "ag_b", "ag_inner"}
    assert d.external == {"simplifyFilename", "fboundp", "newWay", "oldWay", "deepCall",
                          "sprintf"}
    assert d.reaches("ag_a") == {"fboundp", "oldWay"}          # newWay is guarded
    assert d.reaches("ag_b") == {"fboundp", "oldWay", "deepCall", "sprintf"}
    assert d.users("deepCall") == {"ag_inner", "ag_b"}
    assert d.users("simplifyFilename") == {st.LOAD}
    old = [s for s in d.sites if s.function == "oldWay"]
    assert [s.args for s in old] == [3]                         # the string is one word
    assert [s.args for s in d.sites if s.function == "sprintf"] == [None]   # 1 + 2


@pytest.mark.parametrize("body,expected", [
    ("", (0, ())),
    ("a b c", (3, ())),
    ('g(a b) "x y" \'z', (3, ())),
    ("x ?mode \"r\" y", (2, ("mode",))),
    ("a+b c", (2, ())),
    ("a + b", None),
    ("a -1", None),
    ("!flag x~>name", (2, ())),
])
def test_split_args(body, expected) -> None:
    assert st.split_args(body) == expected


def test_called_names_ignores_what_is_inside_strings() -> None:
    assert st.called_names('ag_copyCell("a" "b" "c")') == {"ag_copyCell"}
    assert st.called_names('ag_note("ag_copyCell( fails")') == {"ag_note"}
    assert st.called_names("let((x) x = car(y) x)") == {"car"}


# ------------------------------------------------------- the documented syntax
@pytest.mark.parametrize("name,syntax,least,most,keys", [
    ("car", "car( l_list ) => g_result", 1, 1, ()),
    ("list", "list( [ g_arg1 g_arg2 ... ] ) => l_result", 0, None, ()),
    ("sprintf", "sprintf( {s_var | nil} t_formatString [ g_arg1 ... ] ) => t_string / nil",
     2, None, ()),
    ("dbOpenCellViewByType",
     ("dbOpenCellViewByType( d_libId | t_libName t_cellName t_viewName [ t_viewTypeName "
      "[ t_mode [ d_contToCellView ] ] ] ) => d_cellView / nil"), 3, 6, ()),
    ("dbCopyCellView",
     ("dbCopyCellView( d_cellView t_libName t_cellName t_viewName [ t_viewTypeName ] "
      "[ g_contextId ] ) => d_cellView / nil"), 4, 6, ()),
    ("hiCreateAppForm",
     "hiCreateAppForm( ?name s_formName ?fields l_fields [ ?formTitle t_title ] ) => r_form",
     0, 0, ("name", "fields", "formTitle")),
    ("rest", "rest( g_x @rest l_args ) => t", 1, None, ()),
    ("opt", "opt( g_a @optional g_b g_c ) => t", 1, 3, ()),
    ("getVersion", "getVersion( [ g_subVersion ] ) => t_version", 0, 1, ()),
])
def test_parse_syntax(name, syntax, least, most, keys) -> None:
    arity = st.parse_syntax(syntax, name)
    assert (arity.least, arity.most, arity.keywords) == (least, most, keys)


def test_a_syntax_line_that_cannot_be_read_gives_no_arity() -> None:
    assert st.parse_syntax("foo( [ a )", "foo") is None
    assert st.parse_syntax("bar( a ) => t", "foo") is None
    assert st.parse_syntax("foo( a ", "foo") is None


def test_arity_fits() -> None:
    a = st.Arity(4, 6)
    assert a.fits(4) and a.fits(6) and not a.fits(3) and not a.fits(7)
    assert st.Arity(1, None).fits(40)
    assert not st.Arity(0, 0).fits(0, ("mode",))
    assert st.Arity(0, 0, ("mode",)).fits(0, ("mode",))
    assert str(st.Arity(4, 6)) == "4 to 6" and str(st.Arity(2, None)) == "2 or more"


# ----------------------------------------------- the SKILL and shell it sends
def test_one_call_asks_about_every_function_agent_il_needs(deps) -> None:
    names = sorted(deps.external)
    calls = st.defined_exprs(names)
    assert len(calls) == 1 and calls[0][0] == names
    expr = calls[0][1]
    assert len(expr) < MAX_EXPR_CHARS
    assert skillcheck.check(expr).ok
    Guard(Config()).vet_text(expr)                  # nothing forbidden in it


def test_many_names_are_split_across_calls_that_each_fit() -> None:
    names = [f"someFunction{i:04d}" for i in range(400)]
    calls = st.defined_exprs(names)
    assert len(calls) > 1 and [n for batch, _ in calls for n in batch] == names
    assert all(len(expr) < MAX_EXPR_CHARS for _, expr in calls)


def test_parse_defined() -> None:
    assert st.parse_defined('"YNA"', ["a", "b", "c"]) == {"a": "Y", "b": "N", "c": "A"}
    assert st.parse_defined('"YN\nA"', ["a", "b", "c"]) == {"a": "Y", "b": "N", "c": "A"}
    assert st.parse_defined('"YN"', ["a", "b", "c"]) == {}
    assert st.parse_defined("SKILL error: unbound", ["a"]) == {}


def test_the_documentation_grep_is_read_only_and_names_every_function(deps) -> None:
    names = sorted(deps.external)
    command = st.docs_command("/cad/IC", names)
    assert shell.is_read_only(command)
    for name in names:
        assert f'"{name}"' in command
    with pytest.raises(Exception, match="not a SKILL function name"):
        st.docs_command("/cad/IC", ["car", "x;rm"])


def test_release_from_the_version_line() -> None:
    assert st.release_from(['VERSION "sub-version  IC23.1-64b.ISR8.27"', "AGENT 1.2.0"]) \
        == "sub-version IC23.1-64b.ISR8.27"
    assert st.release_from(["VERSION nil"]) is None
    assert st.release_from(["pong"]) is None


# ------------------------------------------------------- the record and the gate
RELEASE = "sub-version IC-test.23.1"


def record(deps, *, defined=None, docs=..., probes=(), agent_hash="h1") -> dict:
    letters = {fn: "Y" for fn in deps.external}
    letters.update(defined or {})
    if docs is ...:
        docs = {fn: f"{fn}( [ g_a ... ] ) => t" for fn in deps.external}
        docs.pop("dbCopyCellView", None)
    return st.make_record(release=RELEASE, agent_hash=agent_hash, agent_version="1.2.0",
                          when="2026-12-05T00:00:00Z", deps=deps, defined=letters,
                          docs=docs, probes=list(probes))


def test_a_function_that_is_gone_breaks_the_procedures_that_need_it(deps) -> None:
    rec = record(deps, defined={"dbCopyCellView": "N"}, docs={})
    assert rec["functions"]["dbCopyCellView"]["status"] == st.MISSING
    found = st.assess(rec, deps, "h1")
    assert found["ag_copyCell"]["state"] == "broken"
    assert "dbCopyCellView" in found["ag_copyCell"]["why"][0]
    assert "manifest" in found["ag_copyCell"]["instead"]
    assert found["ag_getSch"]["state"] != "broken"
    gate = st.Gate.from_record(rec, deps, "h1")
    with pytest.raises(st.SkillUnsupported, match="dbCopyCellView") as info:
        gate.vet('ag_copyCell("demo_lib" "ota" "agent_scratch")')
    assert "instead: copy_cell rebuilds" in str(info.value)
    with pytest.raises(st.SkillUnsupported, match="not defined"):
        gate.vet('dbCopyCellView(cv "agent_scratch" "x" "schematic")')
    gate.vet('ag_getSch("demo_lib" "ota" "schematic")')
    gate.vet('ag_note("ag_copyCell( would fail here")')


def test_documented_or_unknown_is_a_risk_not_a_refusal(deps) -> None:
    documented = record(deps, defined={"dbCopyCellView": "N"},
                        docs={"dbCopyCellView": "dbCopyCellView( d_a t_b t_c t_d ) => d"})
    assert documented["functions"]["dbCopyCellView"]["status"] == st.DOCUMENTED
    unknown = record(deps, defined={"dbCopyCellView": "N"}, docs=None)
    assert unknown["functions"]["dbCopyCellView"]["status"] == st.UNDEFINED
    for rec in (documented, unknown):
        assert st.assess(rec, deps, "h1")["ag_copyCell"]["state"] == "at_risk"
        st.Gate.from_record(rec, deps, "h1").vet('ag_copyCell("a" "b" "c")')
    autoload = record(deps, defined={"dbCopyCellView": "A"})
    assert autoload["functions"]["dbCopyCellView"]["status"] == st.AUTOLOAD


def test_a_documented_argument_count_that_disagrees_is_a_warning(deps) -> None:
    docs = {fn: f"{fn}( [ g_a ... ] ) => t" for fn in deps.external}
    docs["schCreatePin"] = "schCreatePin( d_cellView d_master t_name ) => d_inst"
    rec = record(deps, docs=docs)
    misfit = rec["functions"]["schCreatePin"]["misfits"]
    assert misfit[0]["args"] == 7 and misfit[0]["procedure"] == "ag_buildCell"
    found = st.assess(rec, deps, "h1")
    for proc in ("ag_buildCell", "ag_makeCell"):          # the caller's caller too
        assert found[proc]["state"] == "at_risk"
        assert any("schCreatePin" in r for r in found[proc]["risks"])
    st.Gate.from_record(rec, deps, "h1").vet('ag_makeCell("/tmp/x.txt")')


def test_behaviour_checks_decide_only_for_the_agent_il_that_ran_them(deps) -> None:
    probes = [st.probe_result("copy", False, "schematic: FAILED"),
              st.probe_result("read", True), st.probe_result("check", None, "timed out")]
    found = st.assess(record(deps, probes=probes), deps, "h1")
    assert found["ag_copyCell"]["state"] == "broken"
    assert found["ag_getSch"]["state"] == "works"
    assert found["ag_check"]["state"] == "untested"        # no verdict is no verdict
    stale = st.assess(record(deps, probes=probes, agent_hash="old"), deps, "h1")
    assert stale["ag_copyCell"]["state"] == "at_risk"
    assert stale["ag_getSch"]["state"] == "untested"


def test_agent_il_that_cannot_load_refuses_every_procedure(deps) -> None:
    rec = record(deps, defined={"simplifyFilename": "N"}, docs={})
    gate = st.Gate.from_record(rec, deps, "h1")
    with pytest.raises(st.SkillUnsupported, match="agent.il cannot load"):
        gate.vet("ag_ping()")


def test_the_summary_counts(deps) -> None:
    rec = record(deps, defined={"dbCopyCellView": "N"}, docs={},
                 probes=[st.probe_result("read", True)])
    s = st.summary(st.assess(rec, deps, "h1"), rec)
    assert s["procedures"]["broken"] == 1 and s["procedures"]["works"] == 3
    assert s["functions"]["missing"] == 1
    assert s["probes"] == {"passed": 1, "failed": 0, "skipped": 0}


def test_a_copy_compared_with_its_original() -> None:
    from bifrost_mcp.topology import Circuit
    a = Circuit.from_netlist(["I R0 analogLib/res r=2k | PLUS=in MINUS=out",
                              "PINS in:input out:output"])
    same = Circuit.from_netlist(["I R0 analogLib/res r=2K | PLUS=in MINUS=out",
                                 "PINS in:input out:output"])
    assert st.same_circuit(a, same) == []
    moved = Circuit.from_netlist(["I R0 analogLib/res r=2k | PLUS=out MINUS=out",
                                  "PINS in:input out:output"])
    assert st.same_circuit(a, moved) == ["R0.PLUS is on out, not in"]


# ------------------------------------------------------------ the gate in the CIW
def test_no_record_means_no_extra_call(tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    ciw.run('ag_copyCell("a" "b" "agent_scratch")')
    assert virtuoso.calls == ['ag_copyCell("a" "b" "agent_scratch")']


def test_a_saved_record_refuses_before_anything_is_typed(tmp_path, deps) -> None:
    ciw, virtuoso, _, cfg = build(tmp_path)
    _, agent_hash, _ = st.agent_dependencies()
    cfg.compat[virtuoso.release] = st.make_record(
        release=virtuoso.release, agent_hash=agent_hash, agent_version="1.2.0", when="now",
        deps=deps, defined={**{f: "Y" for f in deps.external}, "dbCopyCellView": "N"},
        docs={}, probes=[])
    with pytest.raises(st.SkillUnsupported):
        ciw.run('ag_copyCell("a" "b" "agent_scratch")')
    assert virtuoso.calls == ["ag_version_info()"]            # asked once, copy never sent
    ciw.run('ag_getSch("a" "b")')
    with pytest.raises(st.SkillUnsupported):
        ciw.run('ag_copyCell("a" "b" "agent_scratch")')
    assert virtuoso.calls == ["ag_version_info()", 'ag_getSch("a" "b")']
    assert ciw.release == virtuoso.release
    cfg.safety.skill_gate = False
    ciw.run('ag_copyCell("a" "b" "agent_scratch")')           # the designer's way out
    assert virtuoso.calls[-1].startswith("ag_copyCell")
    ciw.forget_release()
    assert ciw.gate is None and ciw.release is None


def test_another_release_is_not_gated_by_this_ones_record(tmp_path, deps) -> None:
    ciw, virtuoso, _, cfg = build(tmp_path)
    cfg.compat["sub-version IC-other.6.1"] = st.make_record(
        release="sub-version IC-other.6.1", agent_hash="x", agent_version="1.2.0",
        when="now", deps=deps, defined={"dbCopyCellView": "N"}, docs={}, probes=[])
    ciw.run('ag_copyCell("a" "b" "agent_scratch")')
    assert virtuoso.calls == ["ag_version_info()", 'ag_copyCell("a" "b" "agent_scratch")']


def test_virtuoso_version_counts_as_the_sessions_one_lookup(lab) -> None:
    srv = lab()
    srv.cfg.compat["sub-version IC-other.6.1"] = {"release": "sub-version IC-other.6.1"}
    srv.virtuoso_version()
    assert srv.SESSION.ciw.release == RELEASE and srv.SESSION.ciw._looked is True


def test_records_survive_a_restart(tmp_path) -> None:
    cfg = Config()
    cfg.compat["r1"] = {"release": "r1", "functions": {"car": {"status": "defined"}}}
    cfg.safety.skill_gate = False
    cfg.save(tmp_path / "c.json")
    back = Config.load(tmp_path / "c.json")
    assert back.compat == cfg.compat and back.safety.skill_gate is False
    assert Config().safety.skill_gate is True


# -------------------------------------------------------------------- the tools
class FakeLab:
    """The session's calls, answering as a Virtuoso of RELEASE would."""

    def __init__(self, deps, *, copy_works=True, defined=None, stamp="works", tx="works",
                 agent="1.6.0", batch="works"):
        self.deps, self.copy_works = deps, copy_works
        #: The agent.il loaded, and how its batches (ag_rqMany) behave: "works";
        #: "blind" (runs a batch whose checksum is wrong); "spill" (one call's
        #: error is given to every call after it).
        self.agent, self.batch = agent, batch
        self.vars: dict[str, str] = {}
        #: One-call transactions on this Virtuoso: "works"; "blind" (reads every
        #: value as unlike every other); "stuck" (a value will not go back).
        self.tx = tx
        self.txplans: dict[str, list[str]] = {}
        self.defined = {f: "Y" for f in deps.external}
        self.defined.update(defined or {})
        self.cells: dict[str, list[str]] = {}
        self.calls: list[str] = []
        self.files: dict[str, str] = {}
        #: The change stamp on this Virtuoso: "works"; "off" (never in use);
        #: "blind" (cannot see an unsaved change); "stale" (hides a saved one).
        self.stamp = stamp
        self.mirror: dict[str, tuple[int, list[str]]] = {}

    # SESSION.ciw.run
    def run(self, expr, *, gated=True, **_):
        self.calls.append(expr)
        if expr == "ag_version_info()":
            return SkillResult("t", "OK", lines=[f'VERSION "{RELEASE}"', f"AGENT {self.agent}"])
        if m := re.match(r'(\w+) = (nil|"\w*")$', expr):
            self.vars[m.group(1)] = m.group(2)
            return SkillResult("t", "OK", lines=[m.group(2)])
        if re.match(r"\w+$", expr) and expr in self.vars:
            return SkillResult("t", "OK", lines=[self.vars[expr]])
        if expr.startswith("buildString("):
            names = re.search(r'parseString\("([^"]*)"\)', expr).group(1).split()
            return SkillResult("t", "OK", lines=['"' + "".join(
                self.defined.get(n, "N") for n in names) + '"'])
        if m := re.match(r'ag_(sch|inst)Sync\("(\w+)" "(\w+)" "(\w+)" (?:"(\w+)" )?'
                         r'"schematic" (\d+) "(\w+)"\)$', expr):
            kind, key, lib, cell, inst, ver, mode = m.groups()
            lines = (FakeSkill(self).get_instance(lib, cell, inst).lines if kind == "inst"
                     else self.cells[f"{lib}/{cell}"])
            return SkillResult("t", "OK", lines=self._sync(f"{key} {lib}/{cell} {inst}",
                                                           int(ver), mode, lines))
        if expr.startswith("list(ag_sameValue("):
            pairs = re.findall(r'ag_sameValue\("([^"]*)" "([^"]*)"\)', expr)
            return SkillResult("t", "OK", lines=["(" + " ".join(
                "t" if skill_same_value(a, b) and self.tx != "blind" else "nil"
                for a, b in pairs) + ")"])
        if m := re.match(r'ag_txPlan\("(\w+)" "([^"]*)"\)$', expr):
            held = self.txplans.setdefault(m.group(1), [])
            held += m.group(2).split(";")
            return SkillResult("t", "OK", lines=[f"TXPLAN {m.group(1)} {len(held)}"])
        if m := re.match(r'ag_txCommit\("(\w+)" "(\w+)" "(\w+)" "schematic" (\d+) '
                         r'"([^"]*)"( t)?\)$', expr):
            return self._tx_commit(*m.groups())
        if m := re.match(r'ag_stampInfo\("(\w+)" "(\w+)"\)$', expr):
            return SkillResult("t", "OK", lines=[
                f"STAMP {m.group(1)}/{m.group(2)}/schematic", "proof t", "open t",
                "modified nil", "files 2", "age 9", "settle 5",
                f"stamp {'nil' if self.stamp == 'off' else 't'}", "on_disk t"])
        if m := re.match(r'ag_stampSelfTest\("(\w+)" "(\w+)" "R0" "r" "(\w+)"\)$', expr):
            FakeSkill(self).set_param(m.group(1), m.group(2), "R0", "r", m.group(3))
            blind = self.stamp == "blind"
            return SkillResult("t", "OK", lines=[
                "STAMPTEST", "set t", f"unsaved_modified {'nil' if blind else 't'}",
                f"unsaved_stamp {'t' if blind else 'nil'}", "saved t", "saved_modified nil"])
        raise AssertionError(f"unexpected SKILL: {expr}")

    # SESSION.ciw.run_batch
    def run_batch(self, exprs, *, corrupt=False, **_):
        """agent.il's ag_rqMany, as this lab's agent.il runs it."""
        self.calls.append(f"ag_rqMany {exprs}{' corrupt' if corrupt else ''}")
        if corrupt and self.batch != "blind":
            return [SkillError("Virtuoso received a corrupted expression and refused to "
                               "evaluate it (checksum mismatch). Nothing was changed.")
                    for _ in exprs]
        out, failed = [], False
        for k, expr in enumerate(exprs, 1):
            if expr == "car(1)" or failed:
                failed = failed or self.batch == "spill"
                out.append(SkillResult(f"t.{k}", "ERR", lines=[
                    "SKILL error:", "*Error* car: argument #1 should be a list"]))
                continue
            answer = {"1+2": ["3"], 'strcat("a" "b")': ['"ab"']}.get(expr)
            out.append(SkillResult(f"t.{k}", "OK", lines=answer) if answer is not None
                       else self.run(expr))
        return out

    def _value(self, lib, cell, inst, param):
        line = next(x for x in self.cells[f"{lib}/{cell}"] if x.startswith(f"I {inst} "))
        return re.search(rf"\b{param}=(\S+)", line).group(1)

    def _tx_commit(self, pid, lib, cell, count, part, fail_last):
        """agent.il's ag_txCommit, over this lab's cells."""
        plan = [c.split(" ") for c in self.txplans.pop(pid, []) + part.split(";")]
        assert len(plan) == int(count)
        stale = [TX_STALE_FMT % (i, p, b, self._value(lib, cell, i, p))
                 for i, p, _, b in plan if self._value(lib, cell, i, p) != b]
        if stale:
            return SkillResult("t", "ERR", lines=[TX_REFUSED_FMT % (lib, cell, "schematic"),
                                                  *stale])
        skill = FakeSkill(self)
        for inst, param, value, _ in plan:
            skill.set_param(lib, cell, inst, param, value)
        rows = [(i, p, v, b, self._value(lib, cell, i, p)) for i, p, v, b in plan]
        ok = [skill_same_value(v, g) for _, _, v, _, g in rows]
        if fail_last:
            ok[-1] = False
        n = len(plan)
        if all(ok):
            return SkillResult("t", "OK", lines=[
                TX_COMMITTED_FMT % (lib, cell, "schematic", n),
                *(TX_ROW_FMT % ("C", i, p, b, v, "ok", g) for i, p, v, b, g in rows),
                "schCheck (0 0)", "saved"])
        for inst, param, _, before in reversed(plan):
            if self.tx != "stuck":
                skill.set_param(lib, cell, inst, param, before)
        lines = [TX_ROLLEDBACK_FMT % (lib, cell, "schematic", n),
                 "why a value read back is not the one asked for",
                 *(TX_ROW_FMT % ("C", i, p, b, v, "ok" if k else "differs", g)
                   for (i, p, v, b, g), k in zip(rows, ok))]
        back = [(i, p, b, self._value(lib, cell, i, p)) for i, p, _, b in plan]
        lines += [TX_ROW_FMT % ("R", i, p, b, b, "ok" if b == g else "differs", g)
                  for i, p, b, g in back]
        if any(b != g for _, _, b, g in back):
            return SkillResult("t", "ERR", lines=[*lines, TX_MIXED])
        return SkillResult("t", "OK", lines=[*lines, "schCheck (0 0)", "saved"])

    def _sync(self, slot, ver, mode, lines):
        """agent.il's ag_mirrorCheck, with this Virtuoso's stamp."""
        held = self.mirror.get(slot)
        if mode != "read" and self.stamp in ("works", "stale") and held and held[0] == ver \
                and (held[1] == lines or self.stamp == "stale"):
            return [f"MIRROR same {ver} stamp"]
        if held and held[0] == ver and held[1] == lines:
            return [f"MIRROR same {ver} read"]
        version = held[0] + 1 if held else 1
        self.mirror[slot] = (version, list(lines))
        return [f"MIRROR changed {version} read", *lines]

    def run_command(self, command, **_):
        from types import SimpleNamespace
        names = re.findall(r'"([A-Za-z_]\w*)"', command)
        body = "".join(f'("{n}"\n"{n}( [ g_a ... ] ) => t"\n"does {n}")\n--\n'
                       for n in names if self.defined.get(n) != "N")
        return SimpleNamespace(stdout=body)

    # SESSION.put_remote and read_circuit
    def put_remote(self, data, path, **_):
        self.files[path] = data.decode()
        return {"verified": True}

    def read_circuit(self, lib, cell, view="schematic"):
        from bifrost_mcp.topology import Circuit
        return Circuit.from_netlist(self.cells[f"{lib}/{cell}"]), None


class FakeSkill:
    """SkillApi, over FakeLab's cells."""

    def __init__(self, lab: FakeLab):
        self.lab = lab

    def _r(self, *lines, status="OK"):
        return SkillResult("t", status, lines=list(lines))

    def version_info(self):
        return self._r(f'VERSION "{RELEASE}"', f"AGENT {self.lab.agent}")

    def list_libs(self, pattern=None):
        return self._r("LIBS 3", "agent_scratch", "analogLib", "demo_lib")

    def cat(self, path, max_lines=2000):
        return self._r("unless( boundp('ag_home) ag_home = 1)")

    def make_cell(self, path, lib, *, confirm=False):
        words = [line.split() for line in self.lab.files[path].splitlines()]
        cell = next(w for w in words if w[0] == "CELL")[2]
        nets = {}
        for w in words:
            if w[0] == "NET":
                nets.setdefault(w[1], []).append(f"{w[2]}={w[3]}")
        params = {}
        for w in words:
            if w[0] == "PARAM":
                params.setdefault(w[1], []).append(f"{w[2]}={w[3]}")
        insts = [w for w in words if w[0] == "INST"]
        lines = [f"SCH {lib}/{cell}/schematic"]
        for w in insts:
            conns = " ".join(f"{t}" for t in nets.get(w[1], []))
            lines.append(f"I {w[1]} {w[2]}/{w[3]} {' '.join(params.get(w[1], []))} | {conns}")
        pins = [w for w in words if w[0] == "PIN"]
        lines.append("PINS " + " ".join(f"{w[1]}:{w[2]}" for w in pins))
        self.lab.cells[f"{lib}/{cell}"] = lines
        return self._r(f"CELL {lib}/{cell}", "saved")

    def get_schematic(self, lib, cell, view="schematic"):
        return self._r(*self.lab.cells[f"{lib}/{cell}"])

    def get_instance(self, lib, cell, inst, view="schematic"):
        line = next(x for x in self.lab.cells[f"{lib}/{cell}"] if x.startswith(f"I {inst} "))
        value = re.search(r"\br=(\S+)", line).group(1)
        return self._r(f"INST {inst}", f"P r = {value}")

    def set_param(self, lib, cell, inst, param, value, view="schematic", *, confirm=False,
                  readback=True):
        from bifrost_mcp import verify
        key = f"{lib}/{cell}"
        self.lab.cells[key] = [re.sub(rf"\b{param}=\S+", f"{param}={value}", x)
                               if x.startswith(f"I {inst} ") else x for x in self.lab.cells[key]]
        r = self._r(f"SETPARAM {inst}.{param}", f"after {value}", "saved")
        r.verification = verify.compare(value, value, source="fake")
        return r

    def copy_cell(self, src_lib, src_cell, dst_lib, dst_cell=None, *, confirm=False):
        if not self.lab.copy_works:
            return self._r(f"COPY {src_lib}/{src_cell}", "schematic: FAILED", "symbol: copied")
        self.lab.cells[f"{dst_lib}/{dst_cell}"] = list(self.lab.cells[f"{src_lib}/{src_cell}"])
        return self._r(f"COPY {src_lib}/{src_cell}", "schematic: copied", "symbol: copied")

    def check(self, lib, cell, view="schematic"):
        return self._r("CHECK ok", "schCheck (0 0)")

    def check_and_save(self, lib, cell, view="schematic", *, confirm=False):
        return self._r("CHECKSAVE ok", "schCheck (0 0)", "saved")

    def get_symbol(self, lib, cell, view="symbol"):
        return self._r("SYMBOL", "PIN in input", "PIN out output", "PIN vss inputOutput")

    def list_views(self, lib, cell):
        return self._r("VIEWS 2", "schematic", "symbol")

    def list_cells(self, lib, pattern=None):
        return self._r("CELLS 1", pattern or "")

    def get_properties(self, lib, cell, view="schematic"):
        return self._r("PROPS 0")

    def get_hierarchy(self, lib, cell, view="schematic", max_depth=6, max_nodes=400):
        return self._r(f"H {lib}/{cell}")


@pytest.fixture
def lab(tmp_path, monkeypatch, deps):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    def make(**kw):
        fake = FakeLab(deps, **kw)
        cfg = Config()
        cfg.path = tmp_path / "config.json"
        monkeypatch.setattr(srv.SESSION, "cfg", cfg)
        monkeypatch.setattr(srv.SESSION.guard, "cfg", cfg)
        monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
        monkeypatch.setattr(srv.SESSION, "run_command", fake.run_command)
        monkeypatch.setattr(srv.SESSION, "put_remote", fake.put_remote)
        monkeypatch.setattr(srv.SESSION, "read_circuit", fake.read_circuit)
        monkeypatch.setattr(srv.SESSION, "skill", FakeSkill(fake))
        monkeypatch.setattr(srv.SESSION.ciw, "cfg", cfg)
        monkeypatch.setattr(srv.SESSION.ciw, "run", fake.run)
        monkeypatch.setattr(srv.SESSION.ciw, "run_batch", fake.run_batch)
        monkeypatch.setattr(srv.SESSION.ciw, "agent_version", None)
        monkeypatch.setattr(srv.SESSION.ciw, "read_all_pages", lambda r: r)
        monkeypatch.setattr(srv.SESSION.ciw, "gate", None)
        monkeypatch.setattr(srv.SESSION.ciw, "release", None)
        monkeypatch.setattr(srv.SESSION.ciw, "_looked", False)
        monkeypatch.setattr(srv, "_DOCS", {"root": "/cad/IC"})
        srv.fake, srv.cfg = fake, cfg
        return srv
    return make


def test_the_quick_self_test_records_the_release(lab) -> None:
    srv = lab()
    out = json.loads(srv.skill_selftest())
    assert out["release"] == RELEASE and out["broken"] == {}
    assert out["summary"]["functions"] == {"defined": len(srv.fake.deps.external)}
    assert "not run" in out["behaviour"]
    assert srv.cfg.compat[RELEASE]["docs"] == "read"
    assert json.loads(Path(srv.cfg.path).read_text())["compat"][RELEASE]["release"] == RELEASE
    assert srv.SESSION.ciw.gate is not None and srv.SESSION.ciw.release == RELEASE
    compat = json.loads(srv.skill_compat())
    assert compat["release"] == RELEASE and compat["broken"] == {}


def test_a_function_gone_from_the_release_is_found_and_gated(lab) -> None:
    srv = lab(defined={"dbCopyCellView": "N"})
    out = json.loads(srv.skill_selftest())
    assert list(out["broken"]) == ["ag_copyCell"]
    assert out["not_defined"] == {"dbCopyCellView": "missing"}
    assert out["next"].startswith("tell the designer")
    assert "ag_copyCell" in srv.SESSION.ciw.gate.broken


def test_the_behaviour_checks_need_the_designers_word(lab) -> None:
    srv = lab()
    out = srv.skill_selftest(behaviour=True)
    assert out.startswith("[policy")
    assert not any(c.startswith("ag_") and c != "ag_version_info()" for c in srv.fake.calls)


def test_the_behaviour_checks_pass_on_a_virtuoso_that_works(lab) -> None:
    srv = lab()
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    assert all(p["ok"] is True for p in out["behaviour"]), out["behaviour"]
    assert out["summary"]["probes"]["passed"] == len(st.PROBES)
    assert out["summary"]["procedures"]["works"] >= 20
    assert "stay in the scratch library" in out["cells_left"]
    (built,) = [c for c in srv.fake.cells if not c.endswith("_cp")]
    assert built.startswith("agent_scratch/bf_selftest_")
    # The change stamp is used from now on, on this release with this agent.il.
    assert "ag_viewStamp" in srv.SESSION.ciw.gate.works
    assert "ag_txCommit" in srv.SESSION.ciw.gate.works
    # The transaction check left the cell's values as it found them.
    assert srv.fake._value(*built.split("/"), "C0", "c") == "1p"
    assert srv.SESSION.mirror.stamp_off_reason is None
    # A later quick re-check keeps this evidence.
    again = json.loads(srv.skill_selftest())
    assert again["summary"]["probes"]["passed"] == len(st.PROBES)
    assert srv.SESSION.mirror.stamp_off_reason is None


def test_a_stamp_that_cannot_see_unsaved_changes_is_refused(lab) -> None:
    """The mirror stays; every check reads the cell instead of trusting the stamp."""
    srv = lab(stamp="blind")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (stamp,) = [p for p in out["behaviour"] if p["name"] == "stamp"]
    assert stamp["ok"] is False and "modifiedButNotSaved" in stamp["detail"]
    assert "ag_viewStamp" in out["broken"] and "ag_schSync" not in out["broken"]
    assert "every mirror check reads the cell" in out["broken"]["ag_viewStamp"]["instead"]
    assert "modifiedButNotSaved" in srv.SESSION.mirror.stamp_off_reason


def test_a_stamp_that_hides_a_saved_change_is_refused(lab) -> None:
    srv = lab(stamp="stale")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (stamp,) = [p for p in out["behaviour"] if p["name"] == "stamp"]
    assert stamp["ok"] is False and "hid a saved change" in stamp["detail"]
    assert "ag_viewStamp" in out["broken"]


def test_a_stamp_not_in_use_is_no_verdict(lab, monkeypatch) -> None:
    srv = lab(stamp="off")
    monkeypatch.setattr(srv.time, "sleep", lambda s: None)
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (stamp,) = [p for p in out["behaviour"] if p["name"] == "stamp"]
    assert stamp["ok"] is None and "not in use" in stamp["detail"]
    assert not out["broken"]
    # Nothing refuses it, and nothing confirmed it: checks keep reading the cell.
    assert "skill_selftest" in srv.SESSION.mirror.stamp_off_reason


def test_a_value_rule_unlike_the_laptops_refuses_the_one_call_commit(lab) -> None:
    """tx_commit then sets and re-reads one change at a time."""
    srv = lab(tx="blind")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (tx,) = [p for p in out["behaviour"] if p["name"] == "transaction"]
    assert tx["ok"] is False and "ag_sameValue answered" in tx["detail"]
    assert {"ag_txCommit", "ag_txPlan"} <= set(out["broken"])
    assert "one change at a time" in out["broken"]["ag_txCommit"]["instead"]
    assert "ag_txCommit" in srv.SESSION.ciw.gate.broken


def test_a_value_that_will_not_go_back_fails_the_transaction_check(lab) -> None:
    srv = lab(tx="stuck")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (tx,) = [p for p in out["behaviour"] if p["name"] == "transaction"]
    assert tx["ok"] is False and "was not put back" in tx["detail"]
    assert "ag_txUndo" in out["broken"]


def test_a_copy_that_fails_is_found_and_copy_cell_rebuilds_instead(lab) -> None:
    srv = lab(copy_works=False)
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    assert list(out["broken"]) == ["ag_copyCell"]
    copy = next(p for p in out["behaviour"] if p["name"] == "copy")
    assert copy["ok"] is False and "schematic: FAILED" in copy["detail"]
    src = next(c for c in srv.fake.cells if not c.endswith("_cp"))
    lib, cell = src.split("/")
    result = json.loads(srv.copy_cell(lib, cell, "agent_scratch", "ota_copy", confirm=True))
    assert "rebuilding from a manifest" in result["copied_by"]
    assert result["verification"]["verified"] is True
    assert srv.fake.cells["agent_scratch/ota_copy"]
    assert "ag_copyCell" in srv.SESSION.ciw.gate.broken


def test_copy_cell_falls_back_when_the_copy_fails_on_a_release_with_no_record(lab) -> None:
    srv = lab(copy_works=False)
    srv.SESSION.skill.make_cell(*_seed(srv))
    result = json.loads(srv.copy_cell("agent_scratch", "seed", "agent_scratch", "seed2",
                                      confirm=True))
    assert result["first_attempt"][1] == "schematic: FAILED"
    assert result["verification"]["verified"] is True
    assert srv.fake.files[next(p for p in srv.fake.files if p.endswith("seed2.txt"))] \
        .splitlines()[1] == "SYMBOL no"                  # the symbol was copied already


def _seed(srv):
    from bifrost_mcp import manifest
    m = st.probe_manifest("agent_scratch", "seed")
    path = "/home/t/.bifrost/cells/seed.txt"
    srv.fake.files[path] = manifest.parse(m).file_text()
    return path, "agent_scratch"


def test_virtuoso_version_says_whether_the_release_has_a_record(lab) -> None:
    srv = lab()
    first = json.loads(srv.virtuoso_version())
    assert "no compatibility record for this release" in first["note"]
    srv.skill_selftest()
    again = json.loads(srv.virtuoso_version())
    assert "nothing is refused" in again["note"]


# ---------------------------------------------------------------- the command
def test_the_command_exits_by_what_it_found(lab, monkeypatch, capsys) -> None:
    from bifrost_mcp import cli
    srv = lab(defined={"dbCopyCellView": "N"})
    monkeypatch.setattr(srv, "vnc_connect", lambda: "{}")
    monkeypatch.setattr(srv.SESSION.link, "close", lambda: None)
    assert cli.main(["selftest"]) == 1
    out = capsys.readouterr().out
    assert out.startswith(RELEASE) and "broken: ag_copyCell" in out and "instead:" in out
    srv.fake.defined["dbCopyCellView"] = "Y"
    assert cli.main(["selftest", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["broken"] == {}


def test_the_command_says_when_it_could_not_run(lab, monkeypatch, capsys) -> None:
    from bifrost_mcp import cli
    srv = lab()

    def refuse():
        raise RuntimeError("no VNC password")
    monkeypatch.setattr(srv, "vnc_connect", refuse)
    monkeypatch.setattr(srv.SESSION.link, "close", lambda: None)
    assert cli.main(["selftest"]) == 2
    assert "could not run" in capsys.readouterr().out


def test_a_batch_that_runs_with_a_wrong_checksum_is_refused(lab) -> None:
    """Batches stop: run_many types its calls one at a time again."""
    srv = lab(batch="blind")
    srv.SESSION.ciw.agent_version = "1.6.0"
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (batch,) = [p for p in out["behaviour"] if p["name"] == "batch"]
    assert batch["ok"] is False and "not refused whole" in batch["detail"]
    assert "'\"ran\"'" in batch["detail"]
    assert "ag_rqMany" in out["broken"] and "one at a time" in out["broken"]["ag_rqMany"]["instead"]
    assert not srv.SESSION.ciw._types_batches()


def test_a_batch_whose_error_spills_into_the_next_call_is_refused(lab) -> None:
    srv = lab(batch="spill")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (batch,) = [p for p in out["behaviour"] if p["name"] == "batch"]
    assert batch["ok"] is False and "['OK', 'ERR', 'ERR']" in batch["detail"]
    assert "ag_join" in out["broken"]


def test_an_agent_il_before_batches_gives_the_batch_check_no_verdict(lab) -> None:
    srv = lab(agent="1.5.0")
    out = json.loads(srv.skill_selftest(behaviour=True, confirm=True))
    (batch,) = [p for p in out["behaviour"] if p["name"] == "batch"]
    assert batch["ok"] is None and "agent.il 1.5.0 is loaded" in batch["detail"]
    assert not any("ag_rqMany" in c for c in srv.fake.calls)
    assert "ag_rqMany" not in out["broken"]
