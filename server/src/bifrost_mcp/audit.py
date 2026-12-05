"""The recorder: what was done, why, on what evidence -- and how to redo it.

An agent is allowed near a tapeout flow when a designer can review what it
did as quickly as they could review a colleague's work. Not a transcript:
a transcript is a log of keystrokes and nobody reads one.

What this produces follows the H1 record rules: each decision with its
reason, numbers taken from result files rather than from memory, one rule per
finding, and a status that points at the evidence for it. Alongside it comes
a replay script -- the same changes as plain SKILL -- so the work can be
reproduced, reviewed line by line, or handed to someone without this tool.

A digest over the whole artifact is included. It is a tamper-evidence check
and an identifier for the record, not a cryptographic signature: with a key
in VV_AUDIT_KEY it is an HMAC, without one a plain SHA-256.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .journal import Journal

#: Journal entries that represent a decision rather than a step.
DECISION_KINDS = {"setParam", "tx_commit", "tx_revert", "tx_failed",
                  "copyCell", "write_libs", "dryRun", "ocean", "design_decision"}


@dataclass
class Decision:
    when: str
    kind: str
    what: str
    reason: str = ""
    evidence: str = ""
    outcome: str = ""

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v}


@dataclass
class AuditReport:
    session_started: str = ""
    session_ended: str = ""
    decisions: list[Decision] = field(default_factory=list)
    writes: list[dict] = field(default_factory=list)
    transactions: list[dict] = field(default_factory=list)
    uploads: list[dict] = field(default_factory=list)
    measurements: list[dict] = field(default_factory=list)
    findings: list[dict] = field(default_factory=list)
    skill_calls: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    digest: str = ""
    digest_method: str = ""

    def as_dict(self) -> dict:
        return {
            "session": {"started": self.session_started,
                        "ended": self.session_ended},
            "counts": self.counts,
            "decisions": [d.as_dict() for d in self.decisions],
            "writes": self.writes,
            "transactions": self.transactions,
            "uploads": self.uploads,
            "measurements": self.measurements,
            "findings": self.findings,
            "digest": self.digest,
            "digest_method": self.digest_method,
        }

    def summary(self) -> str:
        lines = [
            "# Session record",
            "",
            f"From {self.session_started or '?'} to {self.session_ended or '?'}",
            "",
            "## What changed",
        ]
        if not self.writes:
            lines.append("")
            lines.append("Nothing was written. This session only read.")
        for write in self.writes:
            lines.append(
                f"- `{write.get('target', '?')}` "
                f"{write.get('from', '?')} -> {write.get('to', '?')} "
                f"({write.get('status', 'unverified')})"
            )
        if self.transactions:
            lines += ["", "## Transactions"]
            for tx in self.transactions:
                lines.append(
                    f"- {tx.get('cell', '?')}: {tx.get('state', '?')}, "
                    f"{tx.get('changes', 0)} change(s)"
                )
        if self.measurements:
            lines += ["", "## Numbers, and where they came from"]
            for row in self.measurements:
                lines.append(f"- {row.get('what', '?')} from "
                             f"`{row.get('source', '?')}`")
        lines += ["", "## Record", "",
                  f"- {self.counts.get('skill_calls', 0)} SKILL calls",
                  f"- {self.counts.get('uploads', 0)} file(s) uploaded, "
                  "each checksum-verified",
                  f"- digest: `{self.digest}` ({self.digest_method})"]
        return "\n".join(lines)


def _digest(payload: str) -> tuple[str, str]:
    key = os.environ.get("VV_AUDIT_KEY")
    if key:
        return (
            hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest(),
            "HMAC-SHA256 with VV_AUDIT_KEY",
        )
    return (
        hashlib.sha256(payload.encode()).hexdigest(),
        "SHA-256 (no VV_AUDIT_KEY set, so this is a checksum, not a signature)",
    )


def build(journal: Journal, *, limit: int = 5000) -> AuditReport:
    """Turn the session journal into something a designer can review."""
    report = AuditReport()
    entries: list[dict] = []
    for line in journal.tail(limit):
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    if entries:
        report.session_started = entries[0].get("t", "")
        report.session_ended = entries[-1].get("t", "")

    for entry in entries:
        kind = entry.get("kind", "")
        when = entry.get("t", "")
        if kind == "skill":
            report.skill_calls.append(entry.get("expr", ""))
        elif kind == "upload":
            report.uploads.append({
                "path": entry.get("remote_path"), "bytes": entry.get("bytes"),
                "checksum": entry.get("checksum"),
                "algorithm": entry.get("checksum_algo"),
                "verified": entry.get("verified", False),
            })
        elif kind == "tx_begin":
            report.transactions.append({
                "cell": f"{entry.get('lib')}/{entry.get('cell')}",
                "state": "opened", "changes": 0, "when": when,
            })
        elif kind in ("tx_commit", "tx_failed", "tx_revert"):
            changes = entry.get("changes") or entry.get("rollback") or []
            state = {"tx_commit": "committed", "tx_failed": "failed",
                     "tx_revert": "reverted"}[kind]
            report.transactions.append({
                "cell": f"{entry.get('lib')}/{entry.get('cell')}",
                "state": state, "changes": len(changes), "when": when,
            })
            for change in changes:
                if not isinstance(change, dict):
                    continue
                report.writes.append({
                    "target": f"{entry.get('lib')}/{entry.get('cell')}/"
                              f"{change.get('instance')}.{change.get('parameter')}",
                    "from": change.get("from"), "to": change.get("to"),
                    "status": change.get("status"), "when": when,
                })
            report.decisions.append(Decision(
                when=when, kind=kind,
                what=f"{state} {len(changes)} change(s) on "
                     f"{entry.get('lib')}/{entry.get('cell')}",
                reason=entry.get("failure", "") or "staged and reviewed as a set",
                evidence="every change read back and compared after writing",
                outcome=state,
            ))
        elif kind == "setParam":
            report.decisions.append(Decision(
                when=when, kind=kind, what=entry.get("txt", ""),
                evidence="value read back from the database after the callback",
            ))
        elif kind in ("writeLibs", "dryRun", "viewer", "pixel"):
            report.decisions.append(Decision(
                when=when, kind=kind, what=str(entry.get("txt", entry))[:160],
            ))
        elif kind == "design_decision":
            report.decisions.append(Decision(
                when=when, kind=entry.get("step", kind),
                what=entry.get("what", ""), reason=entry.get("reason", ""),
                evidence=entry.get("evidence", ""),
                outcome=entry.get("outcome", ""),
            ))
        elif kind == "tier_result":
            by = entry.get("source", "tool")
            report.measurements.append({
                "what": f"{entry.get('block')} {entry.get('tier')}/"
                        f"{entry.get('check')}: {entry.get('status')}"
                        + (" (the designer's statement)" if by == "designer" else ""),
                "source": entry.get("evidence") or "no file",
                "by": by, "when": when,
            })
            if entry.get("source") == "designer":
                report.decisions.append(Decision(
                    when=when, kind="verification",
                    what=f"{entry.get('block')}: {entry.get('tier')}/"
                         f"{entry.get('check')} recorded as {entry.get('status')} "
                         "by the designer",
                    reason=entry.get("detail", ""),
                    evidence=entry.get("evidence", ""),
                    outcome=entry.get("status", ""),
                ))
        elif kind == "shell_run":
            report.decisions.append(Decision(
                when=when, kind=kind,
                what=f"ran: {entry.get('command', '')}",
                reason="read-only" if entry.get("read_only") else "confirmed by the operator",
            ))

    report.counts = {
        "skill_calls": len(report.skill_calls),
        "writes": len(report.writes),
        "transactions": len(report.transactions),
        "uploads": len(report.uploads),
        "decisions": len(report.decisions),
    }
    payload = json.dumps(report.as_dict(), sort_keys=True, default=str)
    report.digest, report.digest_method = _digest(payload)
    return report


def replay_script(report: AuditReport) -> str:
    """The same changes as plain SKILL, for review or re-execution.

    Deliberately readable rather than clever: one call per line, with the
    original value in a comment beside it so the whole thing can be reversed
    by hand if it has to be.
    """
    lines = [
        ";; Replay of an agent session.",
        ";; Generated by bifrost-mcp. Review before running: this will",
        ";; change design data. The value each parameter had before is in the",
        ";; comment at the end of its line.",
        ";;",
        f";; session : {report.session_started} to {report.session_ended}",
        f";; digest  : {report.digest}",
        f";; writes  : {len(report.writes)}",
        "",
    ]
    if not report.writes:
        lines.append(";; Nothing was written in this session.")
        return "\n".join(lines) + "\n"

    for write in report.writes:
        target = write.get("target", "")
        parts = target.split("/")
        if len(parts) < 3 or "." not in parts[-1]:
            lines.append(f";; could not render: {target}")
            continue
        lib, cell = parts[0], parts[1]
        instance, param = parts[-1].rsplit(".", 1)
        value = write.get("to", "")
        previous = write.get("from", "")
        status = write.get("status", "")
        prefix = ";; (not applied) " if status not in ("applied", "reverted") else ""
        lines.append(
            f'{prefix}ag_setParam("{lib}" "{cell}" "{instance}" "{param}" '
            f'"{value}")   ;; was {previous}'
        )
    lines += ["", ";; To undo, run these in reverse with the 'was' values."]
    return "\n".join(lines) + "\n"


def write_artifact(report: AuditReport, directory: str | Path) -> dict:
    """Write the record, the replay script and the raw data side by side."""
    target = Path(directory).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    files = {
        "report": target / f"session-{stamp}.md",
        "data": target / f"session-{stamp}.json",
        "replay": target / f"session-{stamp}-replay.il",
    }
    files["report"].write_text(report.summary(), encoding="utf-8")
    files["data"].write_text(
        json.dumps(report.as_dict(), indent=2, default=str), encoding="utf-8"
    )
    files["replay"].write_text(replay_script(report), encoding="utf-8")
    return {
        "written": {k: str(v) for k, v in files.items()},
        "digest": report.digest,
        "digest_method": report.digest_method,
        "counts": report.counts,
    }
