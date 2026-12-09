"""Answer the user's direct questions during a meeting (MCA-S9, issue #6709).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/ANSWER_DIRECT_MEETING_QUESTIONS.md`` under
``docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership``. This is
meeting-session orchestration, not a new capability. One question runs three existing steps:

1. **Retrieval.** The question shapes a meeting-scoped context bundle through
   :func:`app.meeting_context.context_bundle.assemble_meeting_bundle` (S6), which runs the
   production retrieval call path. If retrieval fails, the answer is ``withheld``: no text, no
   sources, and the composer is never asked.
2. **Composition.** A composer turns the question and the bundle's selected hits into answer text
   plus the hit ids it cites. The default, :func:`extractive_answer`, quotes the best hit that
   shares a content term with the question; it never writes text a source does not contain.
3. **Citation check.** Every cited id must be one of the bundle's selected hits, with a usable
   source link and text. An answer with no citation, or with any citation that does not check
   out, is ``unsupported``: no answer text is shown, never a guess.

The answer goes to the private S8 sidecar (:mod:`app.meeting_context.sidecar_cards`) on both
hosts. Nothing here writes the vault, records memory, emits an outbox event or posts to the
meeting; the bundle never authorizes a write. Question text is not logged.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import ValidationError

from app.meeting_context.context_bundle import MeetingBundleRequest, assemble_meeting_bundle
from app.meeting_context.resolve_context import MeetingContextResolution
from app.meeting_context.sidecar_cards import (
    SIDECAR_BOARD,
    DirectAnswer,
    SidecarCardBoard,
    SourceLink,
)
from app.retrieval.capability import RetrievalHit

#: How many ranked hits one answer may rest on (implementation default).
DIRECT_ANSWER_SOURCE_CAP = 3
#: Longest quoted passage in an extractive answer.
ANSWER_EXCERPT_CHARS = 400

REASON_RETRIEVAL_UNAVAILABLE = "retrieval_unavailable"
REASON_COMPOSER_UNAVAILABLE = "composer_unavailable"
REASON_NO_USABLE_SOURCE = "no_usable_source"
REASON_CITATION_CHECK_FAILED = "citation_check_failed"

_WORD = re.compile(r"\w+", re.UNICODE)
# Question and filler words that say nothing about the subject (English and Swedish).
_STOPWORDS = frozenset(
    """
    about after again also been before could does doing done from have here into just last
    like make made more most much next only other over really should some still than that
    their them then there these they this those through very want was were what when where
    which while will with would week weeks year your yesterday today tomorrow month decide
    decided decision think know tell said says
    alla allt andra annat att bara blev blir både där efter eller finns från förra för
    hade har hur inte kan kommer man med mellan mot när och också ska skulle som till under
    upp vad var vecka veckan vem vilka vilken vilket vill år
    """.split()
)


@dataclass(frozen=True)
class ComposedAnswer:
    """A composer's output: the answer text and the ids of the hits it rests on."""

    text: str
    cited_ids: tuple[str, ...]


Composer = Callable[[str, Sequence[RetrievalHit]], ComposedAnswer]


def _content_terms(text: str) -> set[str]:
    return {
        word
        for word in (match.group(0).casefold() for match in _WORD.finditer(text))
        if len(word) >= 4 and not word.isdigit() and word not in _STOPWORDS
    }


def _hit_text(hit: RetrievalHit) -> str:
    return (hit.text or hit.snippet or "").strip()


def extractive_answer(question: str, hits: Sequence[RetrievalHit]) -> ComposedAnswer:
    """Quote the best hit sharing a content term with the question; cite nothing otherwise."""
    terms = _content_terms(question)
    best: tuple[int, int, RetrievalHit] | None = None
    for rank, hit in enumerate(hits):
        overlap = len(terms & _content_terms(_hit_text(hit)))
        if overlap and (best is None or (overlap, -rank) > (best[0], best[1])):
            best = (overlap, -rank, hit)
    if best is None:
        return ComposedAnswer(text="", cited_ids=())
    hit = best[2]
    excerpt = (hit.snippet or hit.text or "").strip()
    if len(excerpt) > ANSWER_EXCERPT_CHARS:
        excerpt = excerpt[: ANSWER_EXCERPT_CHARS - 1].rstrip() + "…"
    return ComposedAnswer(text=excerpt, cited_ids=(hit.object_id,))


def hit_source_link(hit: RetrievalHit) -> SourceLink | None:
    """The hit's source as a sidecar link, or ``None`` when it has no usable source."""
    ref = (hit.source_ref or "").strip()
    if not ref or not _hit_text(hit):
        return None
    title = hit.payload.get("title")
    label = title if isinstance(title, str) and title.strip() else ref.rsplit("/", 1)[-1]
    try:
        return SourceLink(label=label.strip()[:200], ref=ref)
    except ValidationError:
        return None


def check_citations(
    composed: ComposedAnswer, hits: Sequence[RetrievalHit]
) -> tuple[SourceLink, ...] | None:
    """The cited sources, or ``None`` unless every citation is a selected hit with a usable source."""
    if not composed.text.strip() or not composed.cited_ids:
        return None
    by_id = {hit.object_id: hit for hit in hits}
    links: list[SourceLink] = []
    for cited in dict.fromkeys(composed.cited_ids):
        hit = by_id.get(cited)
        link = hit_source_link(hit) if hit is not None else None
        if link is None:
            return None
        links.append(link)
    return tuple(links)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def answer_direct_question(
    *,
    meeting_id: str,
    question: str,
    now: datetime,
    resolution: MeetingContextResolution | None = None,
    composer: Composer = extractive_answer,
    answer_id: str | None = None,
) -> DirectAnswer:
    """Answer one direct question read-only. Pure apart from the retrieval read."""
    now = _aware(now)
    base = {
        "answer_id": answer_id or f"answer-{uuid.uuid4().hex[:12]}",
        "meeting_id": meeting_id,
        "question": question.strip()[:500],
        "answered_at": now,
    }
    try:
        result = assemble_meeting_bundle(
            MeetingBundleRequest(
                meeting_id=meeting_id,
                now=now,
                agenda=question,
                resolution=resolution,
                selected_cap=DIRECT_ANSWER_SOURCE_CAP,
            )
        )
    except Exception:  # noqa: BLE001 - any retrieval failure withholds the answer (fail closed).
        return DirectAnswer(**base, status="withheld", reason=REASON_RETRIEVAL_UNAVAILABLE)

    hits = result.selected_hits
    if not hits:
        return DirectAnswer(**base, status="unsupported", reason=REASON_NO_USABLE_SOURCE)
    try:
        composed = composer(question, hits)
    except Exception:  # noqa: BLE001 - no composition means no answer, never a guess.
        return DirectAnswer(**base, status="withheld", reason=REASON_COMPOSER_UNAVAILABLE)

    sources = check_citations(composed, hits)
    if sources is None:
        reason = REASON_CITATION_CHECK_FAILED if composed.cited_ids else REASON_NO_USABLE_SOURCE
        return DirectAnswer(**base, status="unsupported", reason=reason)
    return DirectAnswer(
        **base,
        status="supported",
        text=composed.text.strip()[:2_000],
        sources=sources,
        bundle_stale_after=result.bundle.expiry.stale_after,
    )


def ask_meeting_question(
    *,
    meeting_id: str,
    question: str,
    now: datetime | None = None,
    resolution: MeetingContextResolution | None = None,
    composer: Composer = extractive_answer,
    board: SidecarCardBoard | None = None,
) -> DirectAnswer:
    """Meeting orchestration entry point: answer the question and show it on the private sidecar."""
    answer = answer_direct_question(
        meeting_id=meeting_id,
        question=question,
        now=now if now is not None else datetime.now(timezone.utc),
        resolution=resolution,
        composer=composer,
    )
    (board if board is not None else SIDECAR_BOARD).publish_answer(answer)
    return answer


__all__ = [
    "DIRECT_ANSWER_SOURCE_CAP",
    "ComposedAnswer",
    "Composer",
    "answer_direct_question",
    "ask_meeting_question",
    "check_citations",
    "extractive_answer",
    "hit_source_link",
]
