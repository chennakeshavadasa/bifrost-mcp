"""All-or-nothing edits: the half-applied change must be impossible."""

from __future__ import annotations

import pytest
from fake_ciw import FakePixelChannel, FakeVirtuoso
from fakes import FakeLink, FakeShell
from test_ciw import _tee

from bifrost_mcp.ciw import Ciw, SkillApi
from bifrost_mcp.config import Config
from bifrost_mcp.errors import PolicyViolation, VVError
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.transaction import DesignTransaction, TransactionStore


def build(tmp_path, lib="agent_scratch"):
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
                           lib=lib, cell="ota_5t")
    return tx, virtuoso, cfg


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
def test_a_clean_commit_applies_everything_and_saves(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True)
    assert out["state"] == "committed"
    assert all(c["status"] == "applied" for c in out["applied"])
    assert virtuoso.devices["M1"]["w"] == "2.4u"
    assert virtuoso.devices["M2"]["w"] == "2.4u"
    assert "saved" in " ".join(out["check_and_save"])


def test_a_commit_needs_confirmation(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    with pytest.raises(PolicyViolation, match="confirm"):
        tx.commit()
    assert virtuoso.devices["M1"]["w"] == "1.2u"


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
    tx, virtuoso, _ = build(tmp_path)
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
    tx, virtuoso, _ = build(tmp_path)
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
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    virtuoso.refuse.add("M2")
    tx.stage("M1", "w", "2.4u")
    tx.stage("M2", "w", "2.4u")
    out = tx.commit(confirm=True, revert_on_failure=False)
    assert out["rolled_back"] == []
    assert virtuoso.devices["M1"]["w"] == "2.4u", "left applied, as asked"


def test_a_committed_transaction_can_be_reverted(tmp_path) -> None:
    tx, virtuoso, _ = build(tmp_path)
    tx.begin()
    tx.stage("M1", "w", "2.4u")
    tx.commit(confirm=True)
    assert virtuoso.devices["M1"]["w"] == "2.4u"
    out = tx.revert(confirm=True)
    assert out["state"] == "reverted" and out["clean"]
    assert virtuoso.devices["M1"]["w"] == "1.2u"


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
    first.stage("M1", "w", "2.4u")
    store.open("work", first)
    first.commit(confirm=True)
    second, _, _ = build(tmp_path)
    store.open("work", second)
    assert store.list()["work"]["state"] == "new"


def test_an_unknown_transaction_name_lists_the_known_ones(tmp_path) -> None:
    store = TransactionStore()
    with pytest.raises(VVError, match="none"):
        store.get("nope")
