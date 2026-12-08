"""All-or-nothing edits: the half-applied change must be impossible.

A commit goes to Virtuoso as one call where agent.il has ag_txCommit (1.5.0;
the fake Virtuoso works it as agent.il does), and a change at a time where it
has not. Tests that hold the change-at-a-time path to its own semantics build
with one_trip=False.
"""

from __future__ import annotations

import bifrost_mcp.transaction as txmod
import pytest
from bifrost_mcp.ciw import MAX_EXPR_CHARS, Ciw, SkillApi
from bifrost_mcp.config import Config
from bifrost_mcp.errors import PolicyViolation, VVError
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.mirror import Mirror
from bifrost_mcp.selftest import Gate
from bifrost_mcp.transaction import PLAN_VALUE, DesignTransaction, TransactionStore
from bifrost_mcp.verify import SUFFIXES, UNITS, compare, parse_si
from fake_ciw import (
    SKILL_SCALES,
    SKILL_UNITS,
    FakePixelChannel,
    FakeVirtuoso,
    skill_same_value,
    skill_si_number,
)
from fakes import FakeLink, FakeShell
from test_ciw import _tee


def build(tmp_path, lib="agent_scratch", *, one_trip=True):
    cfg = Config()
    cfg.set_point("ciw_input", 10, 10)
    cfg.typing.key_delay_s = cfg.typing.newline_delay_s = 0
    cfg.typing.chunk_pause_s = cfg.typing.focus_settle_s = 0
    cfg.safety.actions_per_minute = 100000
    virtuoso = FakeVirtuoso()
    link = FakeLink(FakeShell())
    link.type_text = _tee(link, virtuoso)
    guard = Guard(cfg)
    journal = Journal(tmp_path / "j.jsonl")
    ciw = Ciw(link, cfg, guard, journal, FakePixelChannel(virtuoso))
    tx = DesignTransaction(api=SkillApi(ciw, guard), guard=guard, journal=journal,
                           lib=lib, cell="ota_5t", one_trip=one_trip)
    return tx, virtuoso, cfg


def another(tx: DesignTransaction) -> DesignTransaction:
    """A second transaction in the same session (the same SkillApi)."""
    return DesignTransaction(api=tx.api, guard=tx.guard, journal=tx.journal,
                             lib=tx.lib, cell=tx.cell, read=tx.read)


def sent(virtuoso: FakeVirtuoso, name: str) -> int:
    """How many calls to NAME reached the fake Virtuoso."""
    return sum(1 for call in virtuoso.calls if call.startswith(name + "("))


def add_resistors(virtuoso: FakeVirtuoso, n: int) -> list[str]:
    """N more instances, each with one parameter r = 1k."""
    names = [f"R{i:03d}" for i in range(n)]
    for i, name in enumerate(names):
        virtuoso.devices[name] = {"master": "pdk_lib/res", "r": "1k",
                                  "conns": f"PLUS=a{i} MINUS=b{i}"}
    return names


def widths(virtuoso: FakeVirtuoso) -> tuple[str, str, str]:
    return tuple(virtuoso.devices[d]["w"] for d in ("M1", "M2", "M5"))


# -- opening ----------------------------------------------------------------
def test_begin_snapshots_every_device(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    info = tx.begin()
    assert info["state"] == "open"
    assert info["devices_snapshotted"] == len(virtuoso.devices)
    assert tx.baseline["M1"]["w"] == "1.2u"
    assert "Nothing has been written" in info["note"]


def test_a_transaction_outside_the_allowlist_is_refused(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path, lib="pdk_lib")
    with pytest.raises(PolicyViolation, match="allowlist"):
        tx.begin()
    assert virtuoso.calls == []


def test_an_ocr_baseline_is_refused(tmp_path) -> None:
    """A transaction must be able to put things back character for character."""
    tx, _, _ = build(tmp_path)
    original = tx.api.ciw.read_all_pages

    def inexact(result, **kwargs):
        merged = original(result, **kwargs)
        merged.exact = False
        return merged

    tx.api.ciw.read_all_pages = inexact
    with pytest.raises(VVError, match="OCR"):
        tx.begin()


# -- staging ----------------------------------------------------------------
def test_staging_writes_nothing(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    before = list(virtuoso.calls)
    row = tx.stage("M1", "w", "2.4u")
    assert row == {"instance": "M1", "parameter": "w", "from": "1.2u",
                   "to": "2.4u", "status": "staged"}
    assert virtuoso.calls == before
    assert virtuoso.devices["M1"]["w"] == "1.2u"


def test_staging_an_unknown_instance_is_refused(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    with pytest.raises(VVError, match="not an instance"):
        tx.stage("M99", "w", "1u")


def test_staging_a_parameter_that_cannot_be_put_back_is_refused(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    with pytest.raises(VVError, match="could not be put back"):
        tx.stage("M1", "vth", "0.4")


def test_staging_before_begin_is_refused(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    with pytest.raises(VVError, match="not open"):
        tx.stage("M1", "w", "1u")


# -- committing -------------------------------------------------------------
@pytest.mark.parametrize("one_trip", [True, False], ids=["one_trip", "per_change"])
def test_a_clean_commit_applies_everything_and_saves(tmp_path, one_trip) -> None:
    tx, virtuoso, _ = build(tmp_path, one_trip=one_trip)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)
    assert out["state"] == "committed"
    assert all(c["status"] == "applied" for c in out["applied"])
    assert virtuoso.devices["M1"]["w"] == "2.4u"
    assert virtuoso.devices["M2"]["w"] == "2.4u"
    assert "saved" in " ".join(out["check_and_save"])
    if one_trip:
        assert out["how"] == "one_trip" and out["calls"] == 1
        assert sent(virtuoso, "ag_txCommit") == 1 and sent(virtuoso, "ag_setParam") == 0
        assert virtuoso.saves == 1
    else:
        assert out["how"] == "per_change"
        assert out["one_trip_off"] == "transactions.one_trip is false"
        assert sent(virtuoso, "ag_txCommit") == 0 and sent(virtuoso, "ag_setParam") == 2


def test_a_commit_needs_confirmation(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M5", "w", "8u")
    with pytest.raises(PolicyViolation, match="confirm"):
        tx.commit()
    assert virtuoso.devices["M5"]["w"] == "4u"


def test_committing_nothing_is_refused(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    with pytest.raises(VVError, match="nothing staged"):
        tx.commit(confirm=True)


# -- the whole point --------------------------------------------------------
def test_a_failed_change_rolls_back_the_ones_that_worked(tmp_path) -> None:
    """Half a differential pair resized is worse than none of it.

    M2's write is refused by the fake database. M1's already landed, so it
    must be put back before the call returns.
    """
    tx, virtuoso, _ = build(tmp_path, one_trip=False)
    tx.begin()
    virtuoso.refuse.add("M2")
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)

    assert out["state"] == "failed"
    assert out["clean"] is True
    assert "M2.w did not take the value" in out["failure"]
    assert virtuoso.devices["M1"]["w"] == "1.2u", "M1 must have been put back"
    assert virtuoso.devices["M2"]["w"] == "1.2u"
    assert [r["status"] for r in out["rolled_back"]] == ["reverted"]
    assert "back to its starting state" in out["note"]


def test_a_rollback_that_also_fails_is_shouted_about(tmp_path) -> None:
    """The one case a person must look at: a genuinely mixed state."""
    tx, virtuoso, _ = build(tmp_path, one_trip=False)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")

    real_set = tx.api.set_param
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:              # M2's write fails
            virtuoso.refuse.add("M2")
        if calls["n"] == 3:              # and so does M1's rollback
            virtuoso.refuse.add("M1")
        return real_set(*args, **kwargs)

    tx.api.set_param = flaky
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is False
    assert "WARNING" in out["note"] and "needs a person" in out["note"]
    assert any(r["status"] == "revert_failed" for r in out["rolled_back"])


def test_rollback_can_be_switched_off_deliberately(tmp_path) -> None:
    """Only the change-at-a-time path can leave applied changes in place, so
    revert_on_failure=false takes it."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.refuse.add("M2")
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True, revert_on_failure=False)
    assert out["rolled_back"] == []
    assert out["how"] == "per_change" and "revert_on_failure" in out["one_trip_off"]
    assert virtuoso.devices["M1"]["w"] == "2.4u", "left applied, as asked"


@pytest.mark.parametrize("one_trip", [True, False], ids=["one_trip", "per_change"])
def test_a_committed_transaction_can_be_reverted(tmp_path, one_trip) -> None:
    tx, virtuoso, _ = build(tmp_path, one_trip=one_trip)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    tx.commit(confirm=True)
    assert widths(virtuoso) == ("2.4u", "2.4u", "4u")
    out = tx.revert(confirm=True)
    assert out["state"] == "reverted" and out["clean"]
    assert [r["status"] for r in out["rolled_back"]] == ["reverted", "reverted"]
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")
    assert sent(virtuoso, "ag_txCommit") == (2 if one_trip else 0)
    assert sent(virtuoso, "ag_setParam") == (0 if one_trip else 4)


# -- review -----------------------------------------------------------------
def test_the_diff_reads_as_a_table_and_spots_no_ops(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "1.2u")          # already 1.2u: changes nothing
    diff = tx.diff()
    assert diff["real_changes"] == 1 and diff["no_ops"] == 1
    assert diff["cell"] == "agent_scratch/ota_5t/schematic"


def test_a_reformatted_value_counts_as_a_no_op(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "1.2e-06")       # the same width, written differently
    assert tx.diff()["no_ops"] == 1


# -- the store --------------------------------------------------------------
def test_two_open_transactions_with_one_name_are_refused(tmp_path) -> None:
    store = TransactionStore()
    first, _, _ = build(tmp_path)
    first.begin()
    store.open("work", first)
    second, _, _ = build(tmp_path)
    with pytest.raises(PolicyViolation, match="already open"):
        store.open("work", second)


def test_a_name_can_be_reused_once_the_first_is_done(tmp_path) -> None:
    store = TransactionStore()
    first, _, _ = build(tmp_path)
    first.begin()
    first.stage("M5", "w", "8u")
    store.open("work", first)
    first.commit(confirm=True)
    second, _, _ = build(tmp_path)
    store.open("work", second)
    assert store.list()["work"]["state"] == "new"


def test_an_unknown_transaction_name_lists_the_known_ones(tmp_path) -> None:
    store = TransactionStore()
    with pytest.raises(VVError, match="none"):
        store.get("nope")


# -- staging again, and the snapshot through the mirror ------------------------
def test_staging_a_parameter_again_replaces_the_earlier_value(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    tx.stage("M5", "w", "8u")
    tx.stage("M5", "w", "6u")
    assert [(c.instance, c.param, c.to_value) for c in tx.changes] == [("M5", "w", "6u")]


def test_the_snapshot_is_read_through_the_mirror_and_checked(tmp_path) -> None:
    """tx_begin reads through the schematic mirror with fresh=True: checked
    against Virtuoso every time, and an unchanged cell is not sent again."""
    tx, virtuoso, cfg = build(tmp_path)
    mirror = Mirror(tx.api, cfg)
    tx.read = mirror.read
    tx.begin()
    assert sent(virtuoso, "ag_schSync") == 1 and sent(virtuoso, "ag_getSch") == 0
    second = another(tx)
    second.begin()
    assert sent(virtuoso, "ag_schSync") == 2
    assert mirror.answers["same"] == 1 and mirror.answers["copy"] == 0
    assert second.baseline == tx.baseline and tx.baseline["M1"]["w"] == "1.2u"


# -- one call -----------------------------------------------------------------
def test_one_trip_a_long_plan_goes_in_parts_and_lands_whole(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    names = add_resistors(virtuoso, 100)
    tx.begin()
    for name in names:
        tx.stage(name, "r", "10.5k")
    out = tx.commit(confirm=True)
    assert out["state"] == "committed" and out["how"] == "one_trip"
    assert out["calls"] == 2 == sent(virtuoso, "ag_txPlan") + sent(virtuoso, "ag_txCommit")
    assert all(len(call) <= MAX_EXPR_CHARS for call in virtuoso.calls)
    assert all(virtuoso.devices[name]["r"] == "10.5k" for name in names)
    assert len(out["applied"]) == 100 and virtuoso.saves == 1
    assert sent(virtuoso, "ag_setParam") == 0 and virtuoso.txplans == {}


def test_one_trip_a_lost_part_of_the_plan_writes_nothing(tmp_path) -> None:
    """ag_txCommit is told how many changes the plan has, so a part that never
    arrived is noticed before anything is written."""
    tx, virtuoso, _ = build(tmp_path)
    names = add_resistors(virtuoso, 100)
    tx.begin()
    for name in names:
        tx.stage(name, "r", "10.5k")
    real = tx._plan_calls

    def lossy(changes, fail_last=False):
        calls = real(changes, fail_last)
        assert len(calls) == 2
        return calls[1:]                  # the ag_txPlan part never arrived

    tx._plan_calls = lossy
    out = tx.commit(confirm=True)
    assert out["written"] is False and out["state"] == "open"
    assert out["refused"][0].startswith("MISSING the plan has 25 changes, not 100")
    assert "went missing" in out["note"]
    assert all(virtuoso.devices[name]["r"] == "1k" for name in names)
    del tx._plan_calls
    assert tx.commit(confirm=True)["state"] == "committed"
    assert all(virtuoso.devices[name]["r"] == "10.5k" for name in names)


def test_one_trip_a_value_that_does_not_take_puts_every_value_back(tmp_path) -> None:
    """M2's write is refused. Virtuoso reads every value back before it saves,
    finds M2's is not the one asked for, and puts both back in the same call."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.refuse.add("M2")
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is True
    assert out["how"] == "one_trip" and out["calls"] == 1
    assert out["failure"] == ("M2.w did not take the value asked for "
                              "(asked 2.4u, read back 1.2u)")
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")
    assert [r["status"] for r in out["rolled_back"]] == ["reverted", "reverted"]
    assert "back to its starting state" in out["note"]
    assert sent(virtuoso, "ag_txCommit") == 1 and sent(virtuoso, "ag_setParam") == 0


def test_one_trip_a_callback_that_overrides_the_value_is_caught(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.clamp_to = "1.0u"
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is True
    assert "asked 8u, read back 1.0u" in out["failure"]
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")


def test_one_trip_a_value_that_will_not_go_back_is_shouted_about(tmp_path) -> None:
    """The one case a person must look at. Nothing is saved, so the files on
    disk still hold the cell as it began."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.refuse.add("M2")
    virtuoso.restore_refuse.add("M1")
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is False
    assert "WARNING" in out["note"] and "needs a person" in out["note"]
    assert {r["instance"]: r["status"] for r in out["rolled_back"]} == {
        "M1": "revert_failed", "M2": "reverted"}
    assert virtuoso.saves == 0


def test_one_trip_a_failed_save_puts_every_value_back(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.save_fails = True
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is True
    assert out["failure"] == "dbSave failed"
    assert virtuoso.devices["M5"]["w"] == "4u"
    assert "could not be saved" in out["note"]


def test_one_trip_a_value_changed_since_begin_refuses_the_whole_plan(tmp_path) -> None:
    """Someone resized M5 in Virtuoso after tx_begin. Writing over it, or
    putting the snapshot's value back after a failure, would undo their edit,
    so nothing is written."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.devices["M5"]["w"] = "5u"
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["written"] is False and out["state"] == "failed"
    assert out["stale"] == [{"instance": "M5", "parameter": "w", "then": "4u", "now": "5u"}]
    assert widths(virtuoso) == ("1.2u", "1.2u", "5u") and virtuoso.saves == 0
    assert "begin a new transaction" in out["note"]


def test_one_trip_unsaved_edits_in_virtuoso_hold_the_commit(tmp_path) -> None:
    """The one save must carry no edit but the plan's."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.unsaved = True
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["written"] is False and out["state"] == "open"
    assert out["refused"][0].startswith("UNSAVED")
    assert "Save or discard" in out["note"]
    assert virtuoso.devices["M5"]["w"] == "4u"
    virtuoso.unsaved = False
    assert tx.commit(confirm=True)["state"] == "committed"
    assert virtuoso.devices["M5"]["w"] == "8u"


def test_one_trip_a_dry_run_writes_nothing_and_shows_the_plan(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.dry_run = True
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["dry_run"] is True and tx.state == "open"
    assert [(r["inst"], r["param"], r["before"], r["asked"]) for r in out["would_apply"]] == [
        ("M5", "w", "4u", "8u")]
    assert virtuoso.devices["M5"]["w"] == "4u" and virtuoso.saves == 0


def test_one_trip_a_retry_after_a_lost_answer_is_safe(tmp_path) -> None:
    """The commit landed but its answer was lost. Committing again writes
    nothing: Virtuoso refuses it as stale, and every value it shows is the
    one asked for, so the transaction reports it committed."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    tx.stage("M5", "w", "4.0u")           # the value it has, written another way
    real_run = tx.api.ciw.run
    lost = {"done": False}

    def run(expr, **kwargs):
        result = real_run(expr, **kwargs)
        if expr.startswith("ag_txCommit(") and not lost["done"]:
            lost["done"] = True
            raise VVError("the relay lost the answer")
        return result

    tx.api.ciw.run = run
    with pytest.raises(VVError, match="Committing it again is safe"):
        tx.commit(confirm=True)
    assert tx.state == "open" and widths(virtuoso) == ("2.4u", "2.4u", "4.0u")
    out = tx.commit(confirm=True)
    assert out["state"] == "committed" and out["written"] is False and out["clean"]
    assert "landed" in out["note"] and virtuoso.saves == 1
    assert tx.revert(confirm=True)["clean"] is True
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")


def test_one_trip_a_stale_value_that_is_not_the_one_asked_for_is_no_landing(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    virtuoso.devices["M1"]["w"] = virtuoso.devices["M2"]["w"] = "2.4u"
    tx.stage("M5", "w", "8u")             # untouched since: not landed
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["written"] is False
    assert [s["instance"] for s in out["stale"]] == ["M1", "M2"]


def test_one_trip_a_committed_transaction_reverts_in_one_call(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    tx.commit(confirm=True)
    out = tx.revert(confirm=True)
    assert out["how"] == "one_trip" and out["calls"] == 1 and out["clean"]
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u") and virtuoso.saves == 2


def test_one_trip_a_revert_never_undoes_a_later_edit(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    tx.commit(confirm=True)
    virtuoso.devices["M1"]["w"] = "3u"        # the designer's own edit since
    out = tx.revert(confirm=True)
    assert out["rolled_back"] == [] and tx.state == "committed"
    assert out["refused"] == ["STALE M1 w 2.4u 3u"]
    assert "someone else's edit" in out["note"]
    assert widths(virtuoso) == ("3u", "2.4u", "4u")


def test_one_trip_a_value_the_laptop_doubts_is_put_back(tmp_path, monkeypatch) -> None:
    """Virtuoso's check and the laptop's are one rule (the agreement test
    below). Should they ever differ, the laptop's wins: a second call puts
    every value back."""
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    real = txmod.compare

    def doubting(want, got, **kwargs):
        if (want, got) == ("2.4u", "2.4u"):
            return real("2.4u", "2.5u")
        return real(want, got, **kwargs)

    monkeypatch.setattr(txmod, "compare", doubting)
    out = tx.commit(confirm=True)
    assert out["state"] == "failed" and out["clean"] is True
    assert out["failure"].startswith("Virtuoso's check accepted every value")
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")
    assert sent(virtuoso, "ag_txCommit") == 2


def test_one_trip_fail_last_puts_every_value_back(tmp_path) -> None:
    """skill_selftest's way of testing the put-back on a real Virtuoso."""
    tx, virtuoso, _ = build(tmp_path)
    plan = [("M1", "w", "2.4u", "1.2u"), ("M2", "w", "2.4u", "1.2u")]
    result = tx._send(tx._plan_calls(plan, fail_last=True))
    assert result.lines[0] == "TX ROLLEDBACK agent_scratch/ota_5t/schematic 2"
    assert result.lines[1] == "why a value read back is not the one asked for"
    rows = [(r["kind"], r["inst"], r["verdict"]) for r in tx._rows(result)]
    assert rows == [("C", "M1", "ok"), ("C", "M2", "differs"), ("R", "M1", "ok"), ("R", "M2", "ok")]
    assert widths(virtuoso) == ("1.2u", "1.2u", "4u")


# -- matching ---------------------------------------------------------------------
def test_a_plan_that_unmatches_a_pair_is_refused_unless_meant(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    diff = tx.diff()
    assert diff["unmatched"] == [{"devices": ["M1", "M2"],
                                  "mismatched_parameters": ["w: M1=2.4u vs M2=1.2u"]}]
    assert "allow_unmatched" in diff["warning"]
    calls = list(virtuoso.calls)
    with pytest.raises(PolicyViolation, match="M1 and M2 .w: M1=2.4u vs M2=1.2u."):
        tx.commit(confirm=True)
    assert virtuoso.calls == calls and tx.state == "open"
    out = tx.commit(confirm=True, allow_unmatched=True)
    assert out["state"] == "committed" and widths(virtuoso) == ("2.4u", "1.2u", "4u")


def test_a_pair_mismatched_already_is_not_held_against_a_plan(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    virtuoso.devices["M2"]["w"] = "1.3u"
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    assert "unmatched" not in tx.diff()
    assert tx.commit(confirm=True)["state"] == "committed"


def test_numbers_written_another_way_still_match(tmp_path) -> None:
    tx, _, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4e-06")
    tx.stage("M2", "w", "2400n")
    assert tx.matching() == []


# -- when it goes a change at a time ------------------------------------------------
def test_an_older_agent_il_commits_a_change_at_a_time(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    virtuoso.undefined = {"ag_txCommit", "ag_txPlan"}
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)
    assert out["state"] == "committed" and out["how"] == "per_change"
    assert "older than 1.5.0" in out["one_trip_off"]
    assert widths(virtuoso) == ("2.4u", "2.4u", "4u") and sent(virtuoso, "ag_setParam") == 2
    second = another(tx)                       # the session does not ask again
    second.begin()
    second.stage("M5", "w", "8u")
    assert second.commit(confirm=True)["how"] == "per_change"
    assert sent(virtuoso, "ag_txCommit") == 1


def test_a_compatibility_record_that_refuses_ag_txcommit_is_obeyed(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.api.ciw.gate = Gate(release="IC-test",
                           broken={"ag_txCommit": {"why": ["its check failed"]}})
    tx.begin()
    tx.stage("M5", "w", "8u")
    out = tx.commit(confirm=True)
    assert out["how"] == "per_change"
    assert out["one_trip_off"].endswith("refuses ag_txCommit: its check failed")
    assert sent(virtuoso, "ag_txCommit") == 0 and virtuoso.devices["M5"]["w"] == "8u"


def test_a_value_a_plan_cannot_carry_goes_a_change_at_a_time(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M5", "w", "wbase * 2")
    out = tx.commit(confirm=True)
    assert out["how"] == "per_change" and "space" in out["one_trip_off"]
    assert virtuoso.devices["M5"]["w"] == "wbase * 2"


# -- Virtuoso's check is the laptop's ------------------------------------------------
NUMBERS = ["0", "1", "1.2", "1.20", ".5", "5.", "12", "-3", "+4.5", "1e-6", "1.2e-06",
           "2E3", "1e", "1e+", "1.5.3", "+-1", "x", "0.0"]
ENDINGS = ["", "u", "n", "m", "k", "K", "meg", "MEG", "Meg", "g", "G", "t", "T", "f", "p",
           "um", "nF", "V", "Ohm", "ohm", "kOhm", "megohm", "Hz", "mHz", "e", "mm", "x"]


def test_the_skill_scales_and_units_are_the_laptops() -> None:
    assert SKILL_SCALES == {k: v for k, v in SUFFIXES.items() if k.isascii()}
    assert tuple(SKILL_UNITS) == UNITS


def test_ag_sinumber_reads_a_value_as_parse_si_does() -> None:
    """fake_ciw's port of ag_siNumber, step for step, against verify.parse_si,
    over every value a plan can carry."""
    texts = [n + e for n in NUMBERS for e in ENDINGS if PLAN_VALUE.match(n + e)]
    assert len(texts) > 400
    for text in texts:
        assert skill_si_number(text) == parse_si(text), text


def test_ag_samevalue_accepts_exactly_what_compare_accepts() -> None:
    texts = sorted({n + e for n in NUMBERS for e in ENDINGS[:10] if PLAN_VALUE.match(n + e)}
                   | {"1.2u", "1200n", "1.2e-06", "1.2e-6", "0.0000012", "2.4u", "4u",
                      "4.0u", "4e-6", "10.5k", "10500", "10.5kOhm", "1meg", "1e6"})
    agreed = 0
    for want in texts:
        for got in texts:
            assert skill_same_value(want, got) == compare(want, got).ok, (want, got)
            agreed += skill_same_value(want, got)
    assert agreed > 2 * len(texts)            # not just the identical pairs
