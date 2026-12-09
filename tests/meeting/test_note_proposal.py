"""Transcript-linked post-meeting note proposals and their governed APPLY (#6710)."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.governance import governed_write
from app.meeting_context import note_proposal
from app.meeting_context.note_proposal import (
    MEETING_NOTE_APPLY_ACTION,
    MeetingNoteProposalError,
    apply_meeting_note,
    propose_meeting_note,
)
from app.write_guard import WriteGuard

pytestmark = pytest.mark.not_pg

MEETING = "desk-meeting-6710"
TRANSCRIPT = "Sources/Meetings/desktop-abc/transcript-feedface.md"
TRANSCRIPT_TEXT = """---
artifact_class: meeting_transcript
---
# Meeting transcript — desk-meeting-6710

**[0]** Welcome, let's look at Orion.

**[1]** We agreed to move the Orion launch to March.

**[2]** _[missing segment]_

**[3]** Who owns the vendor follow-up?
"""
RECEIPT = {
    "session_id": MEETING,
    "finalization_state": "feedface" * 8,
    "completeness": "needs_attention",
    "missing_seqs": [2],
    "artifact_refs": {"transcript": TRANSCRIPT},
}
CONSENT = {
    "session_id": MEETING,
    "notice_version": "d3-2026-12-03",
    "notice_language": "sv",
    "acknowledged_at": "2026-12-08T09:00:00Z",
    "remote_providers": [],
}
ITEMS = [
    ("summary", "Orion launch timing reviewed.", [(0, 1)]),
    ("decision", "Orion launch moves to March.", [(1, 1)]),
    ("open_question", "Who owns the vendor follow-up?", [(3, 3)]),
]
HEALTHY = WriteGuard(snapshot_fn=lambda: {"state": "healthy"})
BLOCKED = WriteGuard(snapshot_fn=lambda: {"state": "safe_mode", "reason": "vault health"})


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    path = root / TRANSCRIPT
    path.parent.mkdir(parents=True)
    path.write_text(TRANSCRIPT_TEXT, encoding="utf-8")
    return root


def _files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _propose(vault: Path, **overrides: Any):
    kwargs: dict[str, Any] = {
        "title": "Orion weekly",
        "bundle_id": "bundle-123",
        "now": datetime(2026, 12, 8, 10, 0, tzinfo=UTC),
        "vault_root": vault,
        "finalization_lookup": lambda _meeting: RECEIPT,
        "consent_lookup": lambda _meeting: CONSENT,
    }
    kwargs.update(overrides)
    return propose_meeting_note(MEETING, ITEMS, **kwargs)


def test_proposal_no_direct_write(vault: Path) -> None:
    before = _files(vault)
    proposal = _propose(vault)
    assert proposal.may_write is False
    assert proposal.consent.state == "acknowledged"
    assert proposal.consent.notice_version == "d3-2026-12-03"
    assert proposal.bundle_id == "bundle-123"
    # Building (and rendering) a proposal leaves the vault byte-identical.
    proposal.render()
    assert _files(vault) == before
    assert not (vault / proposal.target_path).exists()

    # A session with no consent receipt is carried as missing, never as given.
    assert _propose(vault, consent_lookup=lambda _meeting: None).consent.state == "missing"

    # The proposal module never writes on its own: the only write is the APPLY seam.
    source = Path(note_proposal.__file__).read_text(encoding="utf-8")
    calls = {
        node.func.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "write_note_relative" in calls
    tree = ast.parse(source)
    propose_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "propose_meeting_note"
    )
    inner = {
        node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        for node in ast.walk(propose_fn)
        if isinstance(node, ast.Call)
    }
    assert not inner & {"write_note_relative", "write_text", "open", "apply_meeting_note"}


def test_apply_uses_governed_path(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = _propose(vault)
    issued: list[dict[str, Any]] = []
    real_issue = governed_write.GovernedWriteAdapter.issue_human_decision_token

    def spy(self: governed_write.GovernedWriteAdapter, **kwargs: Any):
        issued.append(kwargs)
        return real_issue(self, **kwargs)

    monkeypatch.setattr(governed_write.GovernedWriteAdapter, "issue_human_decision_token", spy)

    outcome = apply_meeting_note(
        proposal, actor="note-reviewer", vault_root=vault, write_guard=HEALTHY
    )
    assert outcome.status == "applied"
    assert issued == [
        {
            "action": MEETING_NOTE_APPLY_ACTION,
            "write_class": "durable_effect",
            "actor": "note-reviewer",
            "resource": proposal.target_path,
        }
    ]
    assert outcome.write_receipt is not None and outcome.write_receipt.outcome == "written"
    assert outcome.write_receipt.locator.path == proposal.target_path
    receipt = outcome.authority_receipt
    assert receipt is not None
    assert receipt.outcome == "applied" and receipt.actor == "note-reviewer"
    assert receipt.action == MEETING_NOTE_APPLY_ACTION
    assert receipt.resource == proposal.target_path
    assert (vault / proposal.target_path).read_text(encoding="utf-8") == proposal.render()

    # Re-applying the same proposal is an idempotent replay with no second authority receipt.
    again = apply_meeting_note(
        proposal, actor="note-reviewer", vault_root=vault, write_guard=HEALTHY
    )
    assert again.status == "already_applied" and again.authority_receipt is None

    # A second accepted proposal for the same meeting gets its own note; nothing is dropped.
    second = _propose(vault, title="Orion weekly, take two")
    assert second.target_path != proposal.target_path
    assert (
        apply_meeting_note(
            second, actor="note-reviewer", vault_root=vault, write_guard=HEALTHY
        ).status
        == "applied"
    )

    # A different note already at the target is a conflict: no success, no authority receipt.
    clash = second.model_copy(update={"proposal_id": "meeting-note-clash", "title": "Different"})
    conflict = apply_meeting_note(
        clash, actor="note-reviewer", vault_root=vault, write_guard=HEALTHY
    )
    assert conflict.status == "conflict" and conflict.authority_receipt is None
    assert (vault / second.target_path).read_text(encoding="utf-8") == second.render()


def test_proposal_links_transcript(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = _propose(vault)
    assert proposal.transcript_ref == TRANSCRIPT
    for item in proposal.items:
        assert item.spans and all(span.transcript_ref == TRANSCRIPT for span in item.spans)
    body = proposal.render()
    link = "Sources/Meetings/desktop-abc/transcript-feedface"
    assert f"[[{link}|segments 0–1]]" in body
    assert f"[[{link}|segment 1]]" in body
    assert f"[[{link}|segment 3]]" in body
    assert f'transcript: "{TRANSCRIPT}"' in body
    # The note sits beside its transcript.
    assert proposal.target_path.startswith("Sources/Meetings/desktop-abc/meeting-note-")

    # A span over a gap or an unknown segment is refused, never linked.
    for bad in ([(2, 2)], [(1, 3)], [(9, 9)]):
        with pytest.raises(MeetingNoteProposalError):
            propose_meeting_note(
                MEETING,
                [("decision", "x", bad)],
                vault_root=vault,
                finalization_lookup=lambda _meeting: RECEIPT,
                consent_lookup=lambda _meeting: CONSENT,
            )
    # No finalized transcript, no proposal.
    with pytest.raises(MeetingNoteProposalError):
        _propose(vault, finalization_lookup=lambda _meeting: None)
    # Spans are always verified: a transcript that cannot be read refuses the proposal, so an
    # out-of-range span such as (999, 999) can never be linked (also when vault_root is omitted).
    complete = {**RECEIPT, "missing_seqs": []}
    with pytest.raises(MeetingNoteProposalError):
        _propose(vault.parent / "elsewhere", finalization_lookup=lambda _meeting: complete)
    monkeypatch.setattr(note_proposal, "_default_vault_root", lambda: None)
    with pytest.raises(MeetingNoteProposalError):
        propose_meeting_note(
            MEETING,
            [("decision", "x", [(999, 999)])],
            finalization_lookup=lambda _meeting: complete,
            consent_lookup=lambda _meeting: CONSENT,
        )
    monkeypatch.setattr(note_proposal, "_default_vault_root", lambda: vault)
    with pytest.raises(MeetingNoteProposalError):
        propose_meeting_note(
            MEETING,
            [("decision", "x", [(999, 999)])],
            finalization_lookup=lambda _meeting: complete,
            consent_lookup=lambda _meeting: CONSENT,
        )


def test_blocked_apply_keeps_proposal(vault: Path) -> None:
    proposal = _propose(vault)
    before = _files(vault)
    outcome = apply_meeting_note(
        proposal, actor="note-reviewer", vault_root=vault, write_guard=BLOCKED
    )
    assert outcome.status == "blocked"
    assert outcome.proposal == proposal
    assert outcome.write_receipt is None and outcome.authority_receipt is None
    assert "blocked" in (outcome.blocked_reason or "")
    # No partial note: the vault is exactly as before.
    assert _files(vault) == before

    # The kept proposal applies once writes are allowed again.
    retried = apply_meeting_note(
        outcome.proposal, actor="note-reviewer", vault_root=vault, write_guard=HEALTHY
    )
    assert retried.status == "applied"
    assert (vault / proposal.target_path).is_file()
