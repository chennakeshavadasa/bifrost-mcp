"""The recorder: a record a designer can review, and a script that replays it."""

from __future__ import annotations

import json

import pytest

from bifrost_mcp import audit
from bifrost_mcp.journal import Journal


@pytest.fixture
def journal(tmp_path) -> Journal:
    j = Journal(tmp_path / "s.jsonl")
    j.record("upload", remote_path="~/.bifrost/agent.il", bytes=19646,
             checksum="4494e6ee", checksum_algo="md5", verified=True)
    j.record("skill", token="ab12", expr='ag_getSch("agent_scratch" "ota_5t")')
    j.record("tx_begin", lib="agent_scratch", cell="ota_5t", devices=5)
    j.record("tx_commit", lib="agent_scratch", cell="ota_5t", changes=[
        {"instance": "M1", "parameter": "l", "from": "150n", "to": "600n",
         "status": "applied"},
        {"instance": "M2", "parameter": "l", "from": "150n", "to": "600n",
         "status": "applied"},
    ])
    j.record("shell_run", command="md5sum /tmp/x", read_only=True)
    return j


def test_the_record_names_what_changed(journal: Journal) -> None:
    report = audit.build(journal)
    assert report.counts["writes"] == 2
    targets = {w["target"] for w in report.writes}
    assert targets == {"agent_scratch/ota_5t/M1.l", "agent_scratch/ota_5t/M2.l"}
    assert all(w["from"] == "150n" and w["to"] == "600n" for w in report.writes)


def test_every_decision_carries_its_reason_and_evidence(journal: Journal) -> None:
    """H1: each decision with its reason, status from evidence."""
    report = audit.build(journal)
    commit = [d for d in report.decisions if d.kind == "tx_commit"][0]
    assert commit.reason and commit.evidence
    assert "read back" in commit.evidence
    assert commit.outcome == "committed"


def test_a_read_only_session_says_so(tmp_path) -> None:
    j = Journal(tmp_path / "s.jsonl")
    j.record("skill", token="aa", expr="ag_ping()")
    report = audit.build(j)
    assert report.counts["writes"] == 0
    assert "only read" in report.summary()


def test_uploads_are_recorded_with_their_checksum(journal: Journal) -> None:
    upload = audit.build(journal).uploads[0]
    assert upload["verified"] is True and upload["algorithm"] == "md5"


def test_the_markdown_is_for_a_person_to_read(journal: Journal) -> None:
    text = audit.build(journal).summary()
    assert text.startswith("# Session record")
    assert "agent_scratch/ota_5t/M1.l` 150n -> 600n" in text
    assert "digest" in text


# -- replay -----------------------------------------------------------------
def test_the_replay_script_is_runnable_skill(journal: Journal) -> None:
    script = audit.replay_script(audit.build(journal))
    assert 'ag_setParam("agent_scratch" "ota_5t" "M1" "l" "600n")' in script
    assert ";; was 150n" in script


def test_the_replay_script_says_how_to_undo(journal: Journal) -> None:
    script = audit.replay_script(audit.build(journal))
    assert "To undo" in script
    assert script.count(";; was") == 2, "every line carries its previous value"


def test_the_replay_script_passes_the_skill_checker(journal: Journal) -> None:
    from bifrost_mcp import skillcheck

    report = skillcheck.check(audit.replay_script(audit.build(journal)))
    assert report.ok, report.render()


def test_changes_that_did_not_apply_are_commented_out(tmp_path) -> None:
    j = Journal(tmp_path / "s.jsonl")
    j.record("tx_failed", lib="agent_scratch", cell="ota", failure="M2 refused",
             rollback=[{"instance": "M1", "parameter": "w", "from": "1u",
                        "to": "2u", "status": "reverted"},
                       {"instance": "M2", "parameter": "w", "from": "1u",
                        "to": "2u", "status": "failed"}])
    script = audit.replay_script(audit.build(j))
    assert ";; (not applied) " in script


def test_an_empty_session_still_produces_a_valid_script(tmp_path) -> None:
    script = audit.replay_script(audit.build(Journal(tmp_path / "s.jsonl")))
    assert "Nothing was written" in script


# -- digest -----------------------------------------------------------------
def test_the_digest_changes_when_the_record_does(journal: Journal, tmp_path) -> None:
    first = audit.build(journal).digest
    journal.record("tx_commit", lib="agent_scratch", cell="ota_5t", changes=[
        {"instance": "M3", "parameter": "w", "from": "1u", "to": "2u",
         "status": "applied"}])
    assert audit.build(journal).digest != first


def test_a_key_turns_the_digest_into_an_hmac(journal: Journal, monkeypatch) -> None:
    plain = audit.build(journal)
    monkeypatch.setenv("VV_AUDIT_KEY", "a shared secret")
    keyed = audit.build(journal)
    assert keyed.digest != plain.digest
    assert "HMAC" in keyed.digest_method


def test_without_a_key_it_says_it_is_not_a_signature(journal: Journal) -> None:
    assert "not a signature" in audit.build(journal).digest_method


# -- artifact ---------------------------------------------------------------
def test_the_artifact_writes_three_files(journal: Journal, tmp_path) -> None:
    out = audit.write_artifact(audit.build(journal), tmp_path / "artifacts")
    assert set(out["written"]) == {"report", "data", "replay"}
    from pathlib import Path

    for path in out["written"].values():
        assert Path(path).exists() and Path(path).stat().st_size > 0
    data = json.loads(Path(out["written"]["data"]).read_text())
    assert data["counts"]["writes"] == 2
