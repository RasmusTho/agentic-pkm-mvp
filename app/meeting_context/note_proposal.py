"""Transcript-linked post-meeting note proposals (MCA-S10, issue #6710).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/PROPOSE_POST_MEETING_NOTE.md`` under
``docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Artifact and authority boundaries``: a meeting note
is a human-canonical knowledge artifact that becomes durable only through governed writeback.

Two steps, kept apart:

- :func:`propose_meeting_note` builds a :class:`MeetingNoteProposal` and writes nothing. Every
  item in it links to spans of the session's **finalized** transcript (the finalization receipt's
  ``transcript`` artifact); an item citing a segment the transcript does not hold, or a gap, is
  refused. The proposal carries the session's capture consent state from S2 (#6702) and, when
  given, the id of the context bundle that supported it.
- :func:`apply_meeting_note` is the APPLY step, run only on the user's explicit acceptance. It
  reuses the existing governed write path: a GOV human-decision token
  (``GovernedWriteAdapter.issue_human_decision_token``), WriteGuard, the create-once vault write
  (``write_note_relative``) and the GOV authority receipt. A WriteGuard block happens before any
  write, so it leaves the proposal unchanged and no partial note. An APPLY reports ``applied``
  (with an authority receipt) only when the note was actually written; re-applying an already
  written proposal is ``already_applied`` only if the stored note is byte-identical, and any other
  file at the target is a ``conflict``.

Commitments stay on their own artifact contract; this module does not create them.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.governance.governed_write import AuthorityReceipt, GovernedWriteAdapter
from app.knowledge.contracts import WriteReceipt
from app.knowledge.write_ops import write_note_relative
from app.write_guard import DEFAULT_WRITE_GUARD, WriteGuard, WritesBlockedError

MEETING_NOTE_APPLY_ACTION = "meeting.note_proposal.apply"
MEETING_NOTE_WRITE_CLASS = "durable_effect"
MEETING_NOTE_STATE_OWNER = "knowledge.write_ops"

ConsentState = Literal["acknowledged", "missing"]


class MeetingNoteProposalError(ValueError):
    """A proposal cannot be built: no finalized transcript, or an item without a usable span."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TranscriptSpan(_Frozen):
    """A contiguous run of finalized transcript segments (CDLM ledger sequence numbers)."""

    transcript_ref: str = Field(min_length=1, max_length=500)
    first_seq: int = Field(ge=0)
    last_seq: int = Field(ge=0)

    @field_validator("last_seq")
    @classmethod
    def _ordered(cls, value: int, info: Any) -> int:
        first = info.data.get("first_seq")
        if first is not None and value < first:
            raise ValueError("a transcript span ends before it starts")
        return value

    @property
    def wikilink(self) -> str:
        target = (
            self.transcript_ref[:-3] if self.transcript_ref.endswith(".md") else self.transcript_ref
        )
        segments = (
            f"segment {self.first_seq}"
            if self.first_seq == self.last_seq
            else f"segments {self.first_seq}–{self.last_seq}"
        )
        return f"[[{target}|{segments}]]"


class ProposalItem(_Frozen):
    """One proposed line (summary point, decision, open question) with its transcript spans."""

    section: Literal["summary", "decision", "open_question"]
    text: str = Field(min_length=1, max_length=1_000)
    spans: tuple[TranscriptSpan, ...] = Field(min_length=1)


class ConsentSnapshot(_Frozen):
    """The S2 capture consent state of the session, carried for the reviewer to see."""

    state: ConsentState
    notice_version: str | None = None
    notice_language: str | None = None
    acknowledged_at: str | None = None
    remote_providers: tuple[str, ...] = ()


class MeetingNoteProposal(_Frozen):
    """A reviewable note proposal. Holding one changes nothing in the vault."""

    proposal_id: str = Field(min_length=1, max_length=128)
    meeting_id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=200)
    target_path: str = Field(min_length=1, max_length=500)
    transcript_ref: str = Field(min_length=1, max_length=500)
    finalization_state: str = Field(min_length=1, max_length=128)
    items: tuple[ProposalItem, ...] = Field(min_length=1)
    consent: ConsentSnapshot
    bundle_id: str | None = None
    created_at: datetime
    may_write: Literal[False] = False

    def render(self) -> str:
        """The note body the APPLY step would write."""
        front = [
            "---",
            "artifact_class: meeting_note",
            "note_class: create-once",
            f"meeting_id: {_yaml_scalar(self.meeting_id)}",
            f"transcript: {_yaml_scalar(self.transcript_ref)}",
            f"finalization_state: {_yaml_scalar(self.finalization_state)}",
            f"consent_state: {self.consent.state}",
        ]
        if self.consent.notice_version:
            front.append(f"consent_notice_version: {_yaml_scalar(self.consent.notice_version)}")
        if self.bundle_id:
            front.append(f"context_bundle: {_yaml_scalar(self.bundle_id)}")
        front.append(f"proposal_id: {_yaml_scalar(self.proposal_id)}")
        front.append("---")
        lines = [*front, "", f"# {self.title}", ""]
        for section, heading in (
            ("summary", "Summary"),
            ("decision", "Decisions"),
            ("open_question", "Open questions"),
        ):
            items = [item for item in self.items if item.section == section]
            if not items:
                continue
            lines.extend([f"## {heading}", ""])
            for item in items:
                links = ", ".join(span.wikilink for span in item.spans)
                lines.append(f"- {item.text} ({links})")
            lines.append("")
        target = (
            self.transcript_ref[:-3] if self.transcript_ref.endswith(".md") else self.transcript_ref
        )
        lines.extend(["## Source", "", f"- Transcript: [[{target}]]"])
        return "\n".join(lines).rstrip() + "\n"


def _yaml_scalar(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass(frozen=True)
class ApplyOutcome:
    """The result of APPLY. Only ``applied`` carries an authority receipt; every other status
    keeps the proposal and records no authority for a write that did not happen."""

    status: Literal["applied", "already_applied", "blocked", "conflict"]
    proposal: MeetingNoteProposal
    write_receipt: WriteReceipt | None = None
    authority_receipt: AuthorityReceipt | None = None
    blocked_reason: str | None = None


FinalizationLookup = Callable[[str], Mapping[str, Any] | None]
ConsentLookup = Callable[[str], Mapping[str, Any] | None]


def _default_finalization(meeting_id: str) -> Mapping[str, Any] | None:
    from app.heimdal.meeting_finalization import latest_receipt

    return latest_receipt(meeting_id)


def _default_vault_root() -> Path | None:
    from app.heimdal.meeting_finalization import resolve_vault_root

    return resolve_vault_root()


def _default_consent(
    meeting_id: str, *, vault_root: Path | None = None
) -> Mapping[str, Any] | None:
    from app.receipts.meeting_consent_receipts import get_meeting_consent_receipt

    try:
        # The capture wrote its acknowledgement into the meeting's vault: read it there.
        return get_meeting_consent_receipt(meeting_id, vault_root=vault_root)
    except Exception:  # noqa: BLE001 - an unreadable consent log is shown as missing, never as given.
        return None


def _consent_snapshot(receipt: Mapping[str, Any] | None) -> ConsentSnapshot:
    if not receipt:
        return ConsentSnapshot(state="missing")
    return ConsentSnapshot(
        state="acknowledged",
        notice_version=receipt.get("notice_version"),
        notice_language=receipt.get("notice_language"),
        acknowledged_at=str(receipt["acknowledged_at"]) if receipt.get("acknowledged_at") else None,
        remote_providers=tuple(receipt.get("remote_providers") or ()),
    )


def _transcript_seqs(transcript_text: str) -> set[int]:
    """Sequence numbers that carry transcript text (``**[seq]** text``)."""
    seqs: set[int] = set()
    for line in transcript_text.splitlines():
        if not line.startswith("**[") or "]** " not in line:
            continue
        label, rest = line[3:].split("]** ", 1)
        if label.isdigit() and not rest.startswith("_["):
            seqs.add(int(label))
    return seqs


@dataclass(frozen=True)
class _FinalizedTranscript:
    ref: str
    state: str
    missing: frozenset[int]
    text: str
    root: Path


def _finalized_transcript(
    meeting_id: str, vault_root: Path | None, finalization_lookup: FinalizationLookup
) -> _FinalizedTranscript:
    receipt = finalization_lookup(meeting_id)
    if not receipt:
        raise MeetingNoteProposalError("the meeting has no finalized transcript to link to")
    transcript_ref = str((receipt.get("artifact_refs") or {}).get("transcript") or "")
    state = str(receipt.get("finalization_state") or "")
    if not transcript_ref or not state:
        raise MeetingNoteProposalError("the finalization receipt names no transcript artifact")
    root = vault_root if vault_root is not None else _default_vault_root()
    path = Path(root) / transcript_ref if root is not None else None
    if root is None or path is None or not path.is_file():
        # Without the finalized transcript the spans cannot be verified: refuse, never guess.
        raise MeetingNoteProposalError("the finalized transcript cannot be read to verify spans")
    return _FinalizedTranscript(
        ref=transcript_ref,
        state=state,
        missing=frozenset(int(seq) for seq in receipt.get("missing_seqs") or ()),
        text=path.read_text(encoding="utf-8"),
        root=Path(root),
    )


# Deterministic draft markers (English and Swedish); the user edits the draft before proposing.
_DECISION_MARKERS = (
    "decide",
    "decision",
    "agreed",
    "we will go with",
    "settled on",
    "beslut",
    "bestämde",
    "kom överens",
)


class DraftItem(_Frozen):
    """One editable draft line taken from a single finalized transcript segment."""

    section: Literal["summary", "decision", "open_question"]
    text: str
    first_seq: int
    last_seq: int


class MeetingNoteDraft(_Frozen):
    """An editable starting point for a proposal. Building it writes nothing."""

    meeting_id: str
    transcript_ref: str
    finalization_state: str
    items: tuple[DraftItem, ...]


def draft_meeting_note(
    meeting_id: str,
    *,
    vault_root: Path | None = None,
    finalization_lookup: FinalizationLookup = _default_finalization,
) -> MeetingNoteDraft:
    """Draft decision and open-question lines from the finalized transcript (local, no LLM)."""
    transcript = _finalized_transcript(meeting_id, vault_root, finalization_lookup)
    items: list[DraftItem] = []
    for line in transcript.text.splitlines():
        if not line.startswith("**[") or "]** " not in line:
            continue
        label, text = line[3:].split("]** ", 1)
        text = text.strip()
        if not label.isdigit() or not text or text.startswith("_["):
            continue
        seq = int(label)
        if seq in transcript.missing:
            continue
        lowered = text.casefold()
        if any(marker in lowered for marker in _DECISION_MARKERS):
            section: Literal["decision", "open_question"] = "decision"
        elif text.endswith("?"):
            section = "open_question"
        else:
            continue
        items.append(DraftItem(section=section, text=text[:1_000], first_seq=seq, last_seq=seq))
    return MeetingNoteDraft(
        meeting_id=meeting_id,
        transcript_ref=transcript.ref,
        finalization_state=transcript.state,
        items=tuple(items),
    )


def propose_meeting_note(
    meeting_id: str,
    items: Sequence[tuple[str, str, Sequence[tuple[int, int]]]],
    *,
    title: str | None = None,
    bundle_id: str | None = None,
    now: datetime | None = None,
    vault_root: Path | None = None,
    finalization_lookup: FinalizationLookup = _default_finalization,
    consent_lookup: ConsentLookup | None = None,
) -> MeetingNoteProposal:
    """Build a transcript-linked proposal for a finalized meeting. Writes nothing.

    ``items`` are ``(section, text, [(first_seq, last_seq), ...])`` triples. Every span must fall
    on finalized transcript segments; a span over a gap, a missing segment or an unknown sequence
    number is refused rather than linked.
    """
    transcript = _finalized_transcript(meeting_id, vault_root, finalization_lookup)
    transcript_ref, state, missing = transcript.ref, transcript.state, transcript.missing
    available = _transcript_seqs(transcript.text)
    last_available = max(available, default=-1)

    built: list[ProposalItem] = []
    for section, text, spans in items:
        linked: list[TranscriptSpan] = []
        for first, last in spans:
            span = TranscriptSpan(transcript_ref=transcript_ref, first_seq=first, last_seq=last)
            if span.last_seq > last_available:
                # Bound the span before building its range: an out-of-range span never expands.
                raise MeetingNoteProposalError(
                    f"span {first}-{last} is not on finalized transcript segments"
                )
            covered = set(range(span.first_seq, span.last_seq + 1))
            if covered & missing or not covered <= available:
                raise MeetingNoteProposalError(
                    f"span {first}-{last} is not on finalized transcript segments"
                )
            linked.append(span)
        built.append(ProposalItem(section=section, text=text.strip(), spans=tuple(linked)))  # type: ignore[arg-type]
    if not built:
        raise MeetingNoteProposalError("a proposal needs at least one transcript-linked item")

    proposal_id = f"meeting-note-{uuid.uuid4().hex[:12]}"
    directory = transcript_ref.rsplit("/", 1)[0] if "/" in transcript_ref else ""
    # One target per proposal: two accepted proposals never collide on one create-once path.
    short = hashlib.sha256(f"{meeting_id}\x00{state}\x00{proposal_id}".encode()).hexdigest()[:12]
    target = f"{directory}/meeting-note-{short}.md" if directory else f"meeting-note-{short}.md"
    return MeetingNoteProposal(
        proposal_id=proposal_id,
        meeting_id=meeting_id,
        title=(title or f"Meeting notes — {meeting_id}").strip()[:200],
        target_path=target,
        transcript_ref=transcript_ref,
        finalization_state=state,
        items=tuple(built),
        consent=_consent_snapshot(
            consent_lookup(meeting_id)
            if consent_lookup is not None
            else _default_consent(meeting_id, vault_root=transcript.root)
        ),
        bundle_id=bundle_id,
        created_at=now if now is not None else datetime.now(timezone.utc),
    )


_GOVERNED_WRITE_ADAPTER = GovernedWriteAdapter()


def apply_meeting_note(
    proposal: MeetingNoteProposal,
    *,
    actor: str,
    vault_root: Path | str,
    write_guard: WriteGuard | None = None,
    trace_id: str | None = None,
) -> ApplyOutcome:
    """APPLY an accepted proposal through the governed write path, with its receipts."""
    guard = write_guard or DEFAULT_WRITE_GUARD
    grant = _GOVERNED_WRITE_ADAPTER.issue_human_decision_token(
        action=MEETING_NOTE_APPLY_ACTION,
        write_class=MEETING_NOTE_WRITE_CLASS,
        actor=actor,
        resource=proposal.target_path,
    )
    token = _GOVERNED_WRITE_ADAPTER.validate_decision_token(
        decision_token=grant.decision_token,
        action=MEETING_NOTE_APPLY_ACTION,
        write_class=MEETING_NOTE_WRITE_CLASS,
        actor=actor,
        resource=proposal.target_path,
    )
    try:
        guard.assert_writes_allowed(MEETING_NOTE_APPLY_ACTION)
    except WritesBlockedError as exc:
        return ApplyOutcome(status="blocked", proposal=proposal, blocked_reason=str(exc))
    content = proposal.render()
    target = Path(vault_root) / proposal.target_path
    if target.exists():
        # Compare before writing, so a replay or a clash leaves no conflict artifact behind.
        same = target.is_file() and target.read_text(encoding="utf-8") == content
        if same:
            return ApplyOutcome(status="already_applied", proposal=proposal)
        return ApplyOutcome(
            status="conflict",
            proposal=proposal,
            blocked_reason="the target already holds a different note",
        )
    try:
        write_receipt = write_note_relative(
            proposal.target_path,
            content,
            vault_root=vault_root,
            action=MEETING_NOTE_APPLY_ACTION,
            write_guard=guard,
            writer_identity="meeting-note-proposal",
            create_once=True,
        )
    except WritesBlockedError as exc:
        return ApplyOutcome(status="blocked", proposal=proposal, blocked_reason=str(exc))
    if write_receipt.outcome != "written":
        existing = Path(vault_root) / proposal.target_path
        stored = existing.read_text(encoding="utf-8") if existing.is_file() else None
        if write_receipt.outcome == "already_exists" and stored == content:
            return ApplyOutcome(
                status="already_applied", proposal=proposal, write_receipt=write_receipt
            )
        return ApplyOutcome(
            status="conflict",
            proposal=proposal,
            write_receipt=write_receipt,
            blocked_reason=f"the target already holds a different note ({write_receipt.outcome})",
        )
    authority = _GOVERNED_WRITE_ADAPTER.record_authority_receipt(
        decision_token=token,
        mutation_receipt=cast(Any, write_receipt),
        state_owner=MEETING_NOTE_STATE_OWNER,
        trace_id=trace_id or proposal.proposal_id,
        resource=proposal.target_path,
    )
    return ApplyOutcome(
        status="applied",
        proposal=proposal,
        write_receipt=write_receipt,
        authority_receipt=authority,
    )


class UnknownNoteProposalError(LookupError):
    """No stored proposal has this id for this meeting."""


class NoteProposalStore:
    """Process-local store of server-built proposals and their APPLY outcomes (#6764).

    Hosts accept a proposal by id only, so APPLY never runs on a client-supplied proposal. The
    first ``applied`` outcome is kept with its authority receipt; a replayed acceptance returns
    that original receipt. Proposals are rebuildable from the finalized transcript, so the store
    is not durable.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proposals: dict[str, MeetingNoteProposal] = {}
        self._applied: dict[str, ApplyOutcome] = {}
        # One lock per proposal: acceptances of one proposal from both hosts run one at a time,
        # so a second acceptance sees the first one's outcome instead of racing it to the vault.
        self._apply_locks: dict[str, threading.Lock] = {}

    def put(self, proposal: MeetingNoteProposal) -> MeetingNoteProposal:
        with self._lock:
            self._proposals[proposal.proposal_id] = proposal
        return proposal

    def get(self, meeting_id: str, proposal_id: str) -> MeetingNoteProposal:
        with self._lock:
            proposal = self._proposals.get(proposal_id)
        if proposal is None or proposal.meeting_id != meeting_id:
            raise UnknownNoteProposalError(proposal_id)
        return proposal

    def accept(
        self,
        meeting_id: str,
        proposal_id: str,
        *,
        actor: str,
        vault_root: Path | str,
        write_guard: WriteGuard | None = None,
    ) -> ApplyOutcome:
        proposal = self.get(meeting_id, proposal_id)
        with self._lock:
            apply_lock = self._apply_locks.setdefault(proposal_id, threading.Lock())
        with apply_lock:
            with self._lock:
                applied = self._applied.get(proposal_id)
            if applied is not None:
                return ApplyOutcome(
                    status="already_applied",
                    proposal=applied.proposal,
                    write_receipt=applied.write_receipt,
                    authority_receipt=applied.authority_receipt,
                )
            outcome = apply_meeting_note(
                proposal, actor=actor, vault_root=vault_root, write_guard=write_guard
            )
            if outcome.status == "applied":
                with self._lock:
                    self._applied[proposal_id] = outcome
            return outcome

    def clear(self) -> None:
        with self._lock:
            self._proposals.clear()
            self._applied.clear()
            self._apply_locks.clear()


#: The process store both sidecar hosts use.
NOTE_PROPOSAL_STORE = NoteProposalStore()


__all__ = [
    "MEETING_NOTE_APPLY_ACTION",
    "NOTE_PROPOSAL_STORE",
    "DraftItem",
    "MeetingNoteDraft",
    "NoteProposalStore",
    "UnknownNoteProposalError",
    "draft_meeting_note",
    "MEETING_NOTE_WRITE_CLASS",
    "ApplyOutcome",
    "ConsentSnapshot",
    "MeetingNoteProposal",
    "MeetingNoteProposalError",
    "ProposalItem",
    "TranscriptSpan",
    "apply_meeting_note",
    "propose_meeting_note",
]
