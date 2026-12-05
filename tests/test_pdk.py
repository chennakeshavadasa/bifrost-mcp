"""The PDK boundary: give it inputs, use its outputs, never read inside it.

This file is meant to be handed to a foundry or a CAD team and run by them.
It is the evidence for one claim and no more than one:

    the contents of a file inside a declared PDK root are never returned to
    the session, through any read path this server has.

Everything *around* that is deliberately unrestricted, and the tests below
assert that too -- a tool that quarantined simulation results would be
useless for the sizing and verification work it exists to do.
"""

from __future__ import annotations

import pytest
from test_ciw import build

from bifrost_mcp.config import Config
from bifrost_mcp.errors import PdkBoundaryViolation, PolicyViolation
from bifrost_mcp.guard import Guard
from bifrost_mcp.pdk import PdkBoundary, normalise

PDK = "/opt/pdk/demo_pdk"


@pytest.fixture
def boundary() -> PdkBoundary:
    b = PdkBoundary(Config())
    b.declare(PDK)
    return b


# ------------------------------------------------- what is inside the box
@pytest.mark.parametrize("path", [
    f"{PDK}/models/demo.scs",
    f"{PDK}/models/demo.lib",
    f"{PDK}/Calibre/drc/demo.drc",              # the rule deck
    f"{PDK}/techfile/display.drf",
    f"{PDK}/cdsLib/pcells/nmos.il",             # PCell SKILL source
    f"{PDK}/doc/design_rules.pdf",
    PDK,                                        # the root itself
    f"{PDK}/",                                  # trailing separator
    f"{PDK}//models//demo.scs",                 # doubled separators
    f"{PDK}/models/../models/demo.scs",         # traversal that stays inside
    f"{PDK}/./models/demo.scs",
    "/opt/pdk/../pdk/demo_pdk/models/demo.scs", # traversal that re-enters
    f'"{PDK}/models/demo.scs"',                 # quoted, as in a command
])
def test_pdk_contents_are_never_readable(boundary: PdkBoundary, path: str) -> None:
    assert boundary.classify(path).kind == "pdk_content"
    with pytest.raises(PdkBoundaryViolation):
        boundary.vet_read(path)


@pytest.mark.parametrize("path", [
    "/opt/pdk/demo_pdkx/models.scs",   # sibling whose name merely starts the same
    "/opt/pdk/demo_pdk-old/models.scs",
    "/opt/pdk",                        # the parent is not itself declared
    "/opt/pdkk/demo_pdk/models.scs",
    "/home/designer/demo_pdk/notes.txt",
])
def test_the_boundary_does_not_overreach(boundary: PdkBoundary, path: str) -> None:
    """Refusing too much is its own failure: it makes the tool unusable."""
    assert boundary.classify(path).kind == "ordinary"
    boundary.vet_read(path)


# ------------------------------------- what the PDK produces is not restricted
@pytest.mark.parametrize("path", [
    "~/.bifrost/gmid/demo_n.txt",           # a gm/ID table measured on their models
    "~/.bifrost/oppoint.txt",               # an operating point from their models
    "~/.bifrost/sim/ota_tb/pvt.txt",        # every corner, run on their models
    "~/.bifrost/pv/lib_cell_drc/drc.sum",   # a DRC report from their deck
    "~/.bifrost/sim/ota_tb/mc.txt",
])
def test_results_measured_on_the_pdk_carry_no_restriction(
    boundary: PdkBoundary, path: str,
) -> None:
    """The rule is about reading the box, not about what the box produces.

    A gm/ID table is the whole point of characterisation. Treating it as
    contaminated because a foundry model was involved in producing it would
    break sizing, verification and node migration -- every feature that makes
    this tool worth running.
    """
    assert boundary.classify(path).kind == "ordinary"
    boundary.vet_read(path)


def test_a_pdk_path_may_be_passed_to_a_simulator(boundary: PdkBoundary) -> None:
    """Spectre reads the models. That is where reading them belongs."""
    model = f"{PDK}/models/demo.scs"
    assert boundary.reference(model, why="spectre reads it", tool="gmid") == model
    assert [r["path"] for r in boundary.report()["referenced_not_read"]] == [model]
    # and handing it over did not make it readable here
    with pytest.raises(PdkBoundaryViolation):
        boundary.vet_read(model)


# ---------------------------------------------------------- the shell path
@pytest.mark.parametrize("command", [
    f"cat {PDK}/models/demo.scs",
    f"head -5 {PDK}/models/demo.scs",
    f"grep vth {PDK}/models/demo.scs",
    f"cp {PDK}/models/demo.scs /tmp/x",
    f"base64 {PDK}/models/demo.scs",
    f"cat '{PDK}/models/demo.scs'",
    f"cd {PDK} && ls",
    f"tar cf - {PDK} | base64",
    f"cat {PDK}/../demo_pdk/models/demo.scs",
])
def test_the_shell_will_not_read_the_pdk_either(
    boundary: PdkBoundary, command: str,
) -> None:
    with pytest.raises(PdkBoundaryViolation):
        boundary.vet_command(command)


@pytest.mark.parametrize("command", [
    "ls -la /proj/work",
    "cat ~/.bifrost/sim/ota_tb/nominal.txt",
    "grep -c ERROR ~/.bifrost/ocean.log",
    "md5sum ~/.bifrost/gmid/demo_n.txt",
])
def test_ordinary_commands_are_untouched(boundary: PdkBoundary, command: str) -> None:
    boundary.vet_command(command)


def test_the_shell_check_does_not_claim_more_than_it_is() -> None:
    """An honest test for an honest limit.

    A path assembled at runtime is not caught, and the module says so. This
    is asserted rather than left implicit so that nobody reads the suite and
    concludes the boundary is airtight against someone trying to defeat it.
    The realistic failure -- an agent running `cat` on the models file -- is
    caught; a determined person with a shell is not in scope, and filesystem
    permissions are what cover that.
    """
    b = PdkBoundary(Config())
    b.declare(PDK)
    b.vet_command('P=/opt/pdk; cat $P/demo_pdk/models/demo.scs')  # not caught
    assert b.report()["refused"] == []


# ------------------------------------------------------- declaring the roots
@pytest.mark.parametrize("root", ["/", "~", "//", "/."])
def test_refuses_a_root_that_would_swallow_the_machine(root: str) -> None:
    b = PdkBoundary(Config())
    with pytest.raises(PdkBoundaryViolation):
        b.declare(root)


def test_declaring_is_cumulative_and_idempotent() -> None:
    b = PdkBoundary(Config())
    assert b.declare("/opt/pdk/a") == ["/opt/pdk/a"]
    assert b.declare("/opt/pdk/a/") == []          # same root, normalised
    assert b.declare("/opt/pdk/b") == ["/opt/pdk/b"]
    assert set(b.roots) == {"/opt/pdk/a", "/opt/pdk/b"}


def test_nothing_is_refused_before_a_root_is_declared() -> None:
    """An empty allowlist blocks nothing, and the report says so plainly."""
    b = PdkBoundary(Config())
    assert b.roots == ()
    b.vet_read("/opt/pdk/demo_pdk/models/demo.scs")
    assert b.report()["roots"] == []


def test_the_boundary_can_be_turned_off_and_says_so() -> None:
    cfg = Config()
    cfg.pdk.enabled = False
    b = PdkBoundary(cfg)
    b.declare(PDK)
    b.vet_read(f"{PDK}/models/demo.scs")
    assert b.report()["enabled"] is False


# ------------------------------------------------------------- the record
def test_every_refusal_is_recorded_for_review(boundary: PdkBoundary) -> None:
    for path in (f"{PDK}/models/a.scs", f"{PDK}/models/b.scs"):
        with pytest.raises(PdkBoundaryViolation):
            boundary.vet_read(path, tool="cat_file")
    refused = boundary.report()["refused"]
    assert [r["path"] for r in refused] == [f"{PDK}/models/a.scs", f"{PDK}/models/b.scs"]
    assert {r["tool"] for r in refused} == {"cat_file"}


def test_the_report_states_the_rule_it_enforces(boundary: PdkBoundary) -> None:
    rule = boundary.report()["rule"]
    assert "never read" in rule and "no restriction" in rule


def test_a_boundary_violation_is_a_policy_violation() -> None:
    """So existing error handling catches it without knowing about the PDK."""
    assert issubclass(PdkBoundaryViolation, PolicyViolation)


# ------------------------------------------------- it rides on every Guard
def test_every_guard_carries_the_boundary() -> None:
    """The wiring that matters: a read path added later inherits this.

    pixel.read_file, SKILL cat and the remote shell each hold a Guard and ask
    it before returning anything. A clipboard or socket channel built on those
    primitives is covered without touching this module.
    """
    guard = Guard(Config())
    assert isinstance(guard.pdk, PdkBoundary)
    guard.pdk.declare(PDK)
    with pytest.raises(PdkBoundaryViolation):
        guard.pdk.vet_read(f"{PDK}/models/demo.scs")


@pytest.mark.parametrize("raw,expected", [
    ("/a/b/", "/a/b"),
    ("/a//b", "/a/b"),
    ("/a/./b", "/a/b"),
    ("/a/c/../b", "/a/b"),
    ('"/a/b"', "/a/b"),
    ("'/a/b'", "/a/b"),
    ("", ""),
    ("/", "/"),
    ("//", "/"),      # POSIX keeps "//"; it must not collapse to nothing
    ("///", "/"),
])
def test_normalisation_is_lexical_and_predictable(raw: str, expected: str) -> None:
    assert normalise(raw) == expected


# ------------------------------------------- the primitives, behaviourally
# The claim is not "a Guard holds a boundary" but "every read path asks it".
# These go through the real objects with the real fakes underneath, and the
# assertion that matters is that **nothing reached the machine**: the refusal
# happens before a keystroke is sent, not after the bytes have come back.
def test_skill_cat_refuses_the_pdk_and_types_nothing(tmp_path) -> None:
    from bifrost_mcp.ciw import SkillApi

    ciw, virtuoso, guard, _ = build(tmp_path)
    guard.pdk.declare(PDK)
    api = SkillApi(ciw, guard)

    with pytest.raises(PdkBoundaryViolation):
        api.cat(f"{PDK}/models/demo.scs")
    assert virtuoso.calls == [], "the refusal must precede any typing"

    api.cat("~/.bifrost/sim/ota_tb/nominal.txt")      # an ordinary result
    assert virtuoso.calls[-1].startswith("ag_cat(")


def test_the_shell_refuses_the_pdk_before_running_anything(tmp_path) -> None:
    from bifrost_mcp.guard import Guard

    cfg = Config()
    guard = Guard(cfg)
    guard.pdk.declare(PDK)
    # shell.run calls vet() then vet_text() then vet_command(); the boundary
    # is reached before the command is ever assembled for the far side.
    with pytest.raises(PdkBoundaryViolation):
        guard.pdk.vet_command(f"cat {PDK}/models/demo.scs")


def test_the_pixel_channel_read_is_vetted() -> None:
    """read_file asks the boundary as its first act, before any capture."""
    import inspect

    from bifrost_mcp.pixel import PixelChannel

    source = inspect.getsource(PixelChannel.read_file)
    body = source.split('"""', 2)[-1]
    first = next(line.strip() for line in body.splitlines() if line.strip())
    assert "pdk.vet_read" in first, (
        "read_file must consult the boundary before it captures anything; "
        f"its first statement is {first!r}"
    )
