"""The owner's Review list: notes they have chosen to come back to.

Each listed note is one ``review_return`` commitment, stored through
``app.services.commitment_persistence``. This module decides only when such a commitment
is created, reopened or completed. ``review_state``, ``maturity`` and ``trust`` are never
touched: coming back to a note is a commitment, not a judgement about the note
(``docs/COMMITMENT_AS_FIRST_CLASS/DEFINE_COMMITMENT_VS_NOTE_STATE.md``).
"""

from __future__ import annotations

import datetime
import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from app.domain.commitments import CommitmentRecord, apply_commitment_mutation
from app.knowledge.errors import KnowledgeWriteConflict
from app.services.commitment_persistence import load_commitments, persist_commitment
from app.text.helpers import extract_title
from app.vault.manager import VaultContext
from app.write_guard import DEFAULT_WRITE_GUARD, WriteGuard
from scripts.yaml_roundtrip import load_frontmatter

QUEUE_REVIEW_ACTION_ID = "queue_review"
REVIEW_COMMITMENT_KIND = "review_return"

_MAX_SUMMARY_CHARS = 200


class ReviewListError(RuntimeError):
    """The Review list could not be changed as asked."""


class ReviewItemNotFoundError(ReviewListError):
    """No commitment has the requested id."""


class NotAReviewItemError(ReviewListError):
    """The commitment exists, but it is not on the Review list."""


@dataclass(frozen=True)
class ReviewListChange:
    record: CommitmentRecord
    # What the receipt needs to explain the change: which item, before, after and why.
    transition: dict[str, str | None]
    changed: bool


def queue_note_for_review(
    note_path: str,
    *,
    vault_root: Path,
    write_guard: WriteGuard = DEFAULT_WRITE_GUARD,
) -> ReviewListChange:
    """Put one note on the Review list. A note already there keeps its single item."""
    root = Path(vault_root).expanduser()
    target_ref, text = _read_note(note_path, root)
    frontmatter, body = load_frontmatter(text)
    commitment_id = _commitment_id(frontmatter, target_ref)
    summary = _summary(frontmatter, body, fallback=Path(target_ref).stem)
    # The Daily Briefing drops its whole commitments section over one reference it cannot
    # print on a line, so such a path is left out. The title still names the note.
    reference = target_ref if _is_one_line(target_ref) else None
    context = _vault_context(root)

    existing = _find_listed(context, commitment_id, reference)
    if existing is None:
        record = CommitmentRecord(
            commitment_id=commitment_id,
            commitment_kind=REVIEW_COMMITMENT_KIND,
            state="open",
            target_ref=reference,
            summary=summary,
        )
        try:
            persist_commitment(record, vault_context=context, write_guard=write_guard)
        except KnowledgeWriteConflict:
            # Another request listed the same note between the read and the write.
            existing = _find_listed(context, commitment_id, reference)
            if existing is None or existing.state == "done":
                raise
        else:
            return ReviewListChange(
                record=record,
                transition=_transition(record, before=None, cause="queued_for_review"),
                changed=True,
            )

    if existing.state != "done" and existing.target_ref == reference:
        return ReviewListChange(
            record=existing,
            transition=_transition(existing, before=existing.state, cause="queued_for_review"),
            changed=False,
        )

    to_state = "open" if existing.state == "done" else existing.state
    updated = replace(
        _move(existing, to_state=to_state, basis="queue_review approved by the owner"),
        target_ref=reference,
        summary=summary,
    )
    persist_commitment(updated, vault_context=context, write_guard=write_guard)
    return ReviewListChange(
        record=updated,
        transition=_transition(updated, before=existing.state, cause="queued_for_review"),
        changed=True,
    )


def complete_review(
    commitment_id: str,
    *,
    vault_root: Path,
    today: datetime.date,
    write_guard: WriteGuard = DEFAULT_WRITE_GUARD,
) -> ReviewListChange:
    """Take one item off the Review list because the owner is done with it."""
    context = _vault_context(Path(vault_root).expanduser())
    existing = next(
        (r for r in load_commitments(vault_context=context) if r.commitment_id == commitment_id),
        None,
    )
    if existing is None:
        raise ReviewItemNotFoundError("no commitment has this id")
    if existing.commitment_kind != REVIEW_COMMITMENT_KIND:
        raise NotAReviewItemError("only items on the Review list can be completed here")
    if existing.state == "done":
        return ReviewListChange(
            record=existing,
            transition=_transition(existing, before="done", cause="owner_done"),
            changed=False,
        )
    updated = replace(
        _move(existing, to_state="done", basis="Done pressed by the owner"),
        last_reviewed=today.isoformat(),
    )
    persist_commitment(updated, vault_context=context, write_guard=write_guard)
    return ReviewListChange(
        record=updated,
        transition=_transition(updated, before=existing.state, cause="owner_done"),
        changed=True,
    )


def _move(record: CommitmentRecord, *, to_state: str, basis: str) -> CommitmentRecord:
    return apply_commitment_mutation(
        record,
        to_state=to_state,
        receipt_request={
            "verb": "APPLY",
            "authority": "owner",
            "basis": basis,
            "outcome": "applied",
            "artifact_linkage": record.target_ref or record.commitment_id,
            "instance_provenance": "review_list",
        },
    ).updated


def _transition(
    record: CommitmentRecord, *, before: str | None, cause: str
) -> dict[str, str | None]:
    return {
        "commitment_id": record.commitment_id,
        "transition_family": "commitment_state",
        "before_state": before,
        "after_state": record.state,
        "cause": cause,
    }


def _vault_context(vault_root: Path) -> VaultContext:
    return VaultContext(status="selected", active_vault_path=str(vault_root))


def _find_listed(
    context: VaultContext, commitment_id: str, target_ref: str | None
) -> CommitmentRecord | None:
    """Find the note's item by identity, else an active item that points at the same path."""
    records = [
        r
        for r in load_commitments(vault_context=context)
        if r.commitment_kind == REVIEW_COMMITMENT_KIND
    ]
    by_id = next((r for r in records if r.commitment_id == commitment_id), None)
    if by_id is not None or target_ref is None:
        return by_id
    return next((r for r in records if r.target_ref == target_ref and r.state != "done"), None)


def _read_note(note_path: str, vault_root: Path) -> tuple[str, str]:
    """Return the note's vault-relative path and text."""
    candidate = Path(note_path)
    lexical = candidate if candidate.is_absolute() else vault_root / candidate
    try:
        resolved = lexical.resolve(strict=True)
        relative = resolved.relative_to(vault_root.resolve())
        return relative.as_posix(), resolved.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ReviewListError("the note could not be read inside the vault") from exc


def _commitment_id(frontmatter: object, target_ref: str) -> str:
    raw = (
        frontmatter.get("uuid") or frontmatter.get("id") if isinstance(frontmatter, dict) else None
    )
    try:
        key = str(UUID(str(raw)))
    except ValueError:
        key = hashlib.sha256(target_ref.encode("utf-8")).hexdigest()[:32]
    return f"review-return-{key}"


def _summary(frontmatter: object, body: str, *, fallback: str) -> str:
    declared = frontmatter.get("title") if isinstance(frontmatter, dict) else None
    title = str(declared or "") or extract_title(body, fallback=fallback)
    printable = "".join(ch if ch.isprintable() else " " for ch in title)
    one_line = re.sub(r"\s+", " ", printable).strip()
    return one_line[:_MAX_SUMMARY_CHARS].rstrip() or "Untitled note"


def _is_one_line(value: str) -> bool:
    return value.isprintable() and value == " ".join(value.split())


__all__ = [
    "QUEUE_REVIEW_ACTION_ID",
    "REVIEW_COMMITMENT_KIND",
    "NotAReviewItemError",
    "ReviewItemNotFoundError",
    "ReviewListChange",
    "ReviewListError",
    "complete_review",
    "queue_note_for_review",
]
