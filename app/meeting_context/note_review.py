"""Host logic for reviewing and accepting the post-meeting note proposal (issue #6764).

Both sidecar hosts (the Companion UI shell and an open canvas Chat session, owner decision D6)
call these functions, so the rules hold on each host:

- **Draft** (:func:`read_note_draft`) and **propose** (:func:`create_note_proposal`) write
  nothing. A proposal is built on the server through ``propose_meeting_note`` (every span is
  verified against the finalized transcript) and kept in the process proposal store.
- **Accept** (:func:`accept_note_proposal`) takes only a proposal id and the reviewer. APPLY runs
  on the stored proposal through the governed write path, never on a client-supplied proposal.
  A replayed acceptance returns the original authority receipt.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.governance.governed_write import AuthorityReceipt
from app.meeting_context.note_proposal import (
    NOTE_PROPOSAL_STORE,
    ApplyOutcome,
    MeetingNoteProposal,
    NoteProposalStore,
    draft_meeting_note,
    propose_meeting_note,
)
from app.write_guard import WriteGuard

#: Reviewer recorded on the GOV decision when the host names none (local, single-user v1).
DEFAULT_REVIEWER = "reviewer:local"
MAX_NOTE_ITEMS = 50


class NoteItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    section: Literal["summary", "decision", "open_question"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000)]
    first_seq: int = Field(ge=0)
    last_seq: int = Field(ge=0)


class NoteProposalRequest(BaseModel):
    """The user's edited draft, as either host receives it."""

    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    items: list[NoteItemRequest] = Field(min_length=1, max_length=MAX_NOTE_ITEMS)


class NoteAcceptRequest(BaseModel):
    """Acceptance names only the reviewer; the proposal comes from the server store."""

    model_config = ConfigDict(extra="forbid")

    reviewed_by: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""


def _vault_root() -> Path | None:
    from app.heimdal.meeting_finalization import resolve_vault_root

    return resolve_vault_root()


def read_note_draft(meeting_id: str, *, vault_root: Path | None = None) -> dict[str, Any]:
    draft = draft_meeting_note(
        meeting_id, vault_root=vault_root if vault_root is not None else _vault_root()
    )
    return draft.model_dump(mode="json")


def _proposal_payload(proposal: MeetingNoteProposal) -> dict[str, Any]:
    return {
        "proposal_id": proposal.proposal_id,
        "meeting_id": proposal.meeting_id,
        "title": proposal.title,
        "target_path": proposal.target_path,
        "transcript_ref": proposal.transcript_ref,
        "consent": proposal.consent.model_dump(mode="json"),
        "items": [item.model_dump(mode="json") for item in proposal.items],
        "preview": proposal.render(),
        "may_write": False,
    }


def _capture_title(meeting_id: str) -> str | None:
    """The meeting's current (possibly edited) title while its host still holds it (#6774)."""
    from app.meeting_context.capture_controller import MEETING_CAPTURE

    return MEETING_CAPTURE.meeting_title(meeting_id)


def create_note_proposal(
    meeting_id: str,
    request: NoteProposalRequest,
    *,
    vault_root: Path | None = None,
    store: NoteProposalStore | None = None,
) -> dict[str, Any]:
    proposal = propose_meeting_note(
        meeting_id,
        [(item.section, item.text, [(item.first_seq, item.last_seq)]) for item in request.items],
        title=request.title or _capture_title(meeting_id),
        vault_root=vault_root if vault_root is not None else _vault_root(),
    )
    (store if store is not None else NOTE_PROPOSAL_STORE).put(proposal)
    return _proposal_payload(proposal)


def _receipt_payload(receipt: AuthorityReceipt | None) -> dict[str, Any] | None:
    if receipt is None:
        return None
    return {
        "receipt_id": receipt.receipt_id,
        "decision_id": receipt.decision_id,
        "action": receipt.action,
        "write_class": receipt.write_class,
        "actor": receipt.actor,
        "resource": receipt.resource,
        "outcome": receipt.outcome,
        "state_owner": receipt.state_owner,
        "recorded_at": receipt.recorded_at,
    }


def outcome_payload(outcome: ApplyOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "proposal_id": outcome.proposal.proposal_id,
        "target_path": outcome.proposal.target_path,
        "blocked_reason": outcome.blocked_reason,
        "authority_receipt": _receipt_payload(outcome.authority_receipt),
    }


def accept_note_proposal(
    meeting_id: str,
    proposal_id: str,
    request: NoteAcceptRequest,
    *,
    vault_root: Path,
    store: NoteProposalStore | None = None,
    write_guard: WriteGuard | None = None,
) -> dict[str, Any]:
    outcome = (store if store is not None else NOTE_PROPOSAL_STORE).accept(
        meeting_id,
        proposal_id,
        actor=request.reviewed_by or DEFAULT_REVIEWER,
        vault_root=vault_root,
        write_guard=write_guard,
    )
    return outcome_payload(outcome)


def stored_target(
    meeting_id: str, proposal_id: str, *, store: NoteProposalStore | None = None
) -> str:
    """The stored proposal's vault-relative target (raises ``UnknownNoteProposalError``)."""
    return (
        (store if store is not None else NOTE_PROPOSAL_STORE)
        .get(meeting_id, proposal_id)
        .target_path
    )


__all__ = [
    "DEFAULT_REVIEWER",
    "NoteAcceptRequest",
    "NoteItemRequest",
    "NoteProposalRequest",
    "accept_note_proposal",
    "create_note_proposal",
    "outcome_payload",
    "read_note_draft",
    "stored_target",
]
