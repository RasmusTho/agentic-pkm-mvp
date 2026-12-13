"""Private meeting sidecar cards (MCA-S8, issue #6708).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/SURFACE_PRIVATE_SIDECAR_CARDS.md`` under
``docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Surface and interaction rules`` and
``:: Latency and freshness bounds``.

The sidecar is a private mode of two existing hosts (owner decision D6): the Companion UI shell
and an authorized Chat surface (an open canvas Chat session). It is not a new interaction
surface. Both hosts render the same :class:`SidecarView`, built once by
:func:`build_sidecar_view`, so every rule below holds on each host:

- **High confidence and relevance only.** A card below :data:`CARD_MIN_CONFIDENCE` or
  :data:`CARD_MIN_RELEVANCE` is withheld; it never appears without a direct question.
- **Late cards never render as live (D4).** A card available more than 20 s after its triggering
  utterance, or resting on a context bundle past its ``stale_after``, is shown only as ``stale``.
  A card 60 s or more after the discussion moved on from its topic is withheld.
- **No card over a capture gap.** Each card names the capture segments (CDLM ledger sequence
  numbers) its transcript span rests on. A card whose segments are missing, conflicted or not yet
  received is withheld, and an unknown gap state withholds every card (fail closed).
- **Source-linked, interpretation marked.** Every card carries at least one source link; a model
  interpretation is labelled as interpretation, not as source fact.
- **Read-only and private.** A view declares no actions and its audience is the user alone.
  Nothing here speaks, posts to the meeting, writes the vault, or emits an outbox event.
- **Direct answers (MCA-S9, #6709).** An answer to the user's own direct question is shown in the
  same view. It is ``supported`` only with at least one source; otherwise it is ``unsupported``
  (no answer text, never a guess) or ``withheld`` (retrieval unavailable). A supported answer
  resting on a context bundle past its ``stale_after`` is shown as ``stale``.

The card board is a transient runtime projection (process memory, rebuildable by the meeting
orchestrator); it is not a durable artifact.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

# Owner decision D4 (docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Latency and freshness bounds).
CARD_LATENCY_LIMIT = timedelta(seconds=20)
TOPIC_STALE_LIMIT = timedelta(seconds=60)

#: Implementation defaults for "only relevant, high-confidence cards" (issue #6708 Scope).
CARD_MIN_CONFIDENCE = 0.8
CARD_MIN_RELEVANCE = 0.7

Host = Literal["companion_shell", "chat"]
HOSTS: tuple[Host, ...] = ("companion_shell", "chat")
CardKind = Literal["source", "interpretation"]
CardState = Literal["live", "stale"]
WithheldReason = Literal[
    "below_confidence",
    "below_relevance",
    "capture_gap",
    "gap_state_unknown",
    "topic_moved_on",
    "not_yet_available",
]

INTERPRETATION_LABEL = "Interpretation"
SOURCE_LABEL = "From your notes"

AnswerStatus = Literal["supported", "unsupported", "withheld"]
ANSWER_STATUS_LABELS: dict[str, str] = {
    "supported": SOURCE_LABEL,
    "unsupported": "Unsupported: no source in your notes supports an answer",
    "withheld": "Withheld: retrieval is unavailable",
}


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_ALLOWED_SCHEMES = ("http:", "https:", "obsidian:")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]()<>#!|])")


def _md(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


def _chat_source(source: SourceLink) -> str:
    """An allowed absolute URL becomes a link; a vault path is shown as escaped text."""
    if source.is_absolute_url and not re.search(r"[\s()<>]", source.ref):
        return f"[{_md(source.label)}]({source.ref})"
    return f"{_md(source.label)} ({_md(source.ref)})"


class SourceLink(_Frozen):
    """A link back to the source a card rests on: a vault-relative path or an allowed URL."""

    label: str = Field(min_length=1, max_length=200)
    ref: str = Field(min_length=1, max_length=500)

    @field_validator("ref")
    @classmethod
    def _safe_ref(cls, value: str) -> str:
        # Browsers strip leading/trailing C0 controls and spaces and every tab/newline before
        # parsing a URL, so " javascript:" or "java\tscript:" would become executable. Refuse any
        # control character or surrounding whitespace, then check the scheme of what remains.
        if _CONTROL.search(value) or value.strip() != value:
            raise ValueError("source link contains control characters or surrounding whitespace")
        if _SCHEME.match(value) and not value.lower().startswith(_ALLOWED_SCHEMES):
            raise ValueError("source link scheme is not allowed")
        return value

    @property
    def is_absolute_url(self) -> bool:
        return self.ref.lower().startswith(_ALLOWED_SCHEMES)


class SidecarCard(_Frozen):
    """One card produced by meeting orchestration for the private sidecar."""

    card_id: str = Field(min_length=1, max_length=128)
    meeting_id: str = Field(min_length=1, max_length=256)
    headline: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=2_000)
    kind: CardKind
    sources: tuple[SourceLink, ...] = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    relevance: float = Field(ge=0.0, le=1.0)
    utterance_ended_at: datetime
    available_at: datetime
    bundle_stale_after: datetime | None = None
    topic_moved_on_at: datetime | None = None
    segment_seqs: tuple[int, ...] = Field(min_length=1)


class CardDisplay(_Frozen):
    """A card as a host shows it: its state, its source links and its kind label."""

    card_id: str
    headline: str
    body: str
    kind: CardKind
    kind_label: str
    is_interpretation: bool
    state: CardState
    stale_reasons: tuple[str, ...]
    sources: tuple[SourceLink, ...]
    confidence: float


class WithheldCard(_Frozen):
    card_id: str
    reason: WithheldReason


#: Longest direct question a host accepts (the answer model's ``question`` limit).
MAX_QUESTION_CHARS = 500


class MeetingQuestionRequest(BaseModel):
    """A direct question as either sidecar host receives it (#6763). Its text is never logged."""

    model_config = ConfigDict(extra="forbid")

    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS)
    ]


class DirectAnswer(_Frozen):
    """The answer to one direct question, as meeting orchestration hands it to the sidecar.

    ``supported`` requires answer text and at least one source. ``unsupported`` and ``withheld``
    carry neither, so an unsourced answer can never be shown as fact.
    """

    answer_id: str = Field(min_length=1, max_length=128)
    meeting_id: str = Field(min_length=1, max_length=256)
    question: str = Field(min_length=1, max_length=500)
    status: AnswerStatus
    reason: str = Field(default="", max_length=64)
    text: str = Field(default="", max_length=2_000)
    sources: tuple[SourceLink, ...] = ()
    answered_at: datetime
    bundle_stale_after: datetime | None = None

    @model_validator(mode="after")
    def _status_matches_content(self) -> DirectAnswer:
        if self.status == "supported":
            if not self.text.strip() or not self.sources:
                raise ValueError("a supported answer needs answer text and at least one source")
        elif self.text or self.sources:
            raise ValueError(f"an {self.status} answer carries no answer text and no sources")
        return self


class AnswerDisplay(_Frozen):
    """A direct answer as a host shows it."""

    answer_id: str
    question: str
    status: AnswerStatus
    status_label: str
    text: str
    sources: tuple[SourceLink, ...]
    state: CardState
    stale_reasons: tuple[str, ...]
    answered_at: datetime


class SidecarView(_Frozen):
    """The private sidecar for one meeting at one instant. Declares no actions."""

    meeting_id: str
    host: Host
    audience: Literal["private"] = "private"
    read_only: Literal[True] = True
    actions: tuple[()] = ()
    cards: tuple[CardDisplay, ...] = ()
    withheld: tuple[WithheldCard, ...] = ()
    answers: tuple[AnswerDisplay, ...] = ()
    evaluated_at: datetime


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _gap_seqs(gap_report: Mapping[str, Any]) -> tuple[set[int], set[int]]:
    """``(received, unusable)`` sequence numbers from a CDLM ledger gap report."""
    received = {int(seq) for seq in gap_report.get("received") or ()}
    unusable = {int(seq) for seq in gap_report.get("missing") or ()}
    unusable |= {int(item["seq"]) for item in gap_report.get("needs_attention") or ()}
    return received, unusable


def _withheld_reason(
    card: SidecarCard,
    now: datetime,
    gap_report: Mapping[str, Any] | None,
) -> WithheldReason | None:
    if card.confidence < CARD_MIN_CONFIDENCE:
        return "below_confidence"
    if card.relevance < CARD_MIN_RELEVANCE:
        return "below_relevance"
    if gap_report is None:
        return "gap_state_unknown"
    received, unusable = _gap_seqs(gap_report)
    if any(seq in unusable or seq not in received for seq in card.segment_seqs):
        return "capture_gap"
    if _aware(card.available_at) > now:
        return "not_yet_available"
    moved_on = card.topic_moved_on_at
    if moved_on is not None and now - _aware(moved_on) >= TOPIC_STALE_LIMIT:
        return "topic_moved_on"
    return None


def _stale_reasons(card: SidecarCard, now: datetime) -> tuple[str, ...]:
    reasons: list[str] = []
    if _aware(card.available_at) - _aware(card.utterance_ended_at) > CARD_LATENCY_LIMIT:
        reasons.append("late_card")
    if card.bundle_stale_after is None or now >= _aware(card.bundle_stale_after):
        reasons.append("context_stale")
    return tuple(reasons)


def _answer_display(answer: DirectAnswer, now: datetime) -> AnswerDisplay:
    stale: tuple[str, ...] = ()
    if answer.status == "supported" and (
        answer.bundle_stale_after is None or now >= _aware(answer.bundle_stale_after)
    ):
        stale = ("context_stale",)
    return AnswerDisplay(
        answer_id=answer.answer_id,
        question=answer.question,
        status=answer.status,
        status_label=ANSWER_STATUS_LABELS[answer.status],
        text=answer.text,
        sources=answer.sources,
        state="stale" if stale else "live",
        stale_reasons=stale,
        answered_at=answer.answered_at,
    )


def build_sidecar_view(
    cards: Iterable[SidecarCard],
    *,
    meeting_id: str,
    host: Host,
    now: datetime,
    gap_report: Mapping[str, Any] | None,
    answers: Iterable[DirectAnswer] = (),
) -> SidecarView:
    """Apply the sidecar rules to one meeting's cards for one host. Pure; no side effects."""
    if host not in HOSTS:
        raise ValueError(f"unknown sidecar host {host!r}")
    now = _aware(now)
    shown: list[CardDisplay] = []
    withheld: list[WithheldCard] = []
    for card in cards:
        if card.meeting_id != meeting_id:
            continue
        reason = _withheld_reason(card, now, gap_report)
        if reason is not None:
            withheld.append(WithheldCard(card_id=card.card_id, reason=reason))
            continue
        stale = _stale_reasons(card, now)
        interpretation = card.kind == "interpretation"
        shown.append(
            CardDisplay(
                card_id=card.card_id,
                headline=card.headline,
                body=card.body,
                kind=card.kind,
                kind_label=INTERPRETATION_LABEL if interpretation else SOURCE_LABEL,
                is_interpretation=interpretation,
                state="stale" if stale else "live",
                stale_reasons=stale,
                sources=card.sources,
                confidence=card.confidence,
            )
        )
    shown.sort(key=lambda display: (display.state != "live", display.card_id))
    answered = [
        _answer_display(answer, now)
        for answer in answers
        if answer.meeting_id == meeting_id and _aware(answer.answered_at) <= now
    ]
    answered.sort(key=lambda display: _aware(display.answered_at), reverse=True)
    return SidecarView(
        meeting_id=meeting_id,
        host=host,
        cards=tuple(shown),
        withheld=tuple(withheld),
        answers=tuple(answered),
        evaluated_at=now,
    )


def render_chat_text(view: SidecarView) -> str:
    """The sidecar as one private, read-only Chat message (markdown, no actions)."""
    if not view.cards and not view.answers:
        return "No meeting cards right now."
    lines: list[str] = []
    for answer in view.answers:
        prefix = "Stale — " if answer.state == "stale" else ""
        lines.append(f"**{prefix}Q: {_md(answer.question)}** _({_md(answer.status_label)})_")
        if answer.text:
            lines.append(_md(answer.text))
        if answer.sources:
            lines.append("Sources: " + ", ".join(_chat_source(s) for s in answer.sources))
        lines.append("")
    for card in view.cards:
        prefix = "Stale — " if card.state == "stale" else ""
        lines.append(f"**{prefix}{_md(card.headline)}** _({card.kind_label})_")
        if card.body:
            lines.append(_md(card.body))
        lines.append("Sources: " + ", ".join(_chat_source(s) for s in card.sources))
        lines.append("")
    return "\n".join(lines).rstrip()


class SidecarCardBoard:
    """Transient per-meeting card projection (process memory; rebuildable, never durable)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cards: dict[str, dict[str, SidecarCard]] = {}
        self._answers: dict[str, dict[str, DirectAnswer]] = {}

    def publish(self, card: SidecarCard) -> None:
        with self._lock:
            self._cards.setdefault(card.meeting_id, {})[card.card_id] = card

    def publish_answer(self, answer: DirectAnswer) -> None:
        with self._lock:
            self._answers.setdefault(answer.meeting_id, {})[answer.answer_id] = answer

    def cards_for(self, meeting_id: str) -> tuple[SidecarCard, ...]:
        with self._lock:
            return tuple(self._cards.get(meeting_id, {}).values())

    def answers_for(self, meeting_id: str) -> tuple[DirectAnswer, ...]:
        with self._lock:
            return tuple(self._answers.get(meeting_id, {}).values())

    def clear(self, meeting_id: str | None = None) -> None:
        with self._lock:
            if meeting_id is None:
                self._cards.clear()
                self._answers.clear()
            else:
                self._cards.pop(meeting_id, None)
                self._answers.pop(meeting_id, None)


#: The process card board the host routes read from.
SIDECAR_BOARD = SidecarCardBoard()


def gap_report_or_none(meeting_id: str) -> Mapping[str, Any] | None:
    """The CDLM ledger gap report, or ``None`` when it cannot be read (fail closed)."""
    from app.heimdal.meeting_ledger import build_gap_report

    try:
        return build_gap_report(meeting_id)
    except Exception:  # noqa: BLE001 - an unreadable ledger means unknown gaps, never "no gaps".
        return None


def read_sidecar_view(
    meeting_id: str,
    *,
    host: Host,
    now: datetime | None = None,
    board: SidecarCardBoard | None = None,
) -> SidecarView:
    """Host call site: the board's cards for ``meeting_id`` against the live ledger gap report."""
    source = board if board is not None else SIDECAR_BOARD
    return build_sidecar_view(
        source.cards_for(meeting_id),
        meeting_id=meeting_id,
        host=host,
        now=now if now is not None else datetime.now(timezone.utc),
        gap_report=gap_report_or_none(meeting_id),
        answers=source.answers_for(meeting_id),
    )


__all__ = [
    "ANSWER_STATUS_LABELS",
    "CARD_LATENCY_LIMIT",
    "CARD_MIN_CONFIDENCE",
    "CARD_MIN_RELEVANCE",
    "HOSTS",
    "INTERPRETATION_LABEL",
    "MAX_QUESTION_CHARS",
    "SIDECAR_BOARD",
    "TOPIC_STALE_LIMIT",
    "AnswerDisplay",
    "AnswerStatus",
    "CardDisplay",
    "DirectAnswer",
    "MeetingQuestionRequest",
    "SidecarCard",
    "SidecarCardBoard",
    "SidecarView",
    "SourceLink",
    "WithheldCard",
    "build_sidecar_view",
    "gap_report_or_none",
    "read_sidecar_view",
    "render_chat_text",
]
