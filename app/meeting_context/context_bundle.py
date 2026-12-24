"""Meeting profile over the production retrieval context bundle (MCA-S6, #6706).

This is not a new capability. It shapes a retrieval request from meeting
inputs (the agenda, the participant/project resolution from
``resolve_meeting_context`` (#6701), and recent transcript turns), runs the
production retrieval call path (``app.retrieval.capability.retrieve`` and
``app.retrieval.production_bundle.emit_bundle_from_response``), and returns
the resulting ``ContextBundle`` with meeting scope and freshness:

- ``may_write`` is always false; the bundle never authorizes writeback;
- every excluded item carries a reason (unselected ranked hits, ambiguous or
  unresolved references, turns outside the freshness window);
- ``stale_after`` follows the owner-set refresh bound (D4, 120 s). A bundle
  past ``stale_after`` stays inspectable, but ``authority_at`` returns no
  current authority for it.

``docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`` governs the bundle shape; this
module does not re-specify it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from app.context_bundles.schema import (
    AuthorityFlags,
    BundleScope,
    BundleTrigger,
    ContextBundle,
    ExcludedItem,
    ExpiryPosture,
)
from app.meeting_context.resolve_context import MeetingContextResolution
from app.receipts.bundle_receipts import BundleReceipt
from app.retrieval.capability import RetrievalHit, RetrievalRequest, retrieve
from app.retrieval.production_bundle import emit_bundle_from_response

# Owner decision D4 (docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Latency and freshness bounds).
CONTEXT_REFRESH_INTERVAL = timedelta(seconds=120)

MEETING_TRIGGER_TYPE = "meeting_turn"
DEFAULT_SELECTED_CAP = 5
DEFAULT_RETRIEVAL_K = 8
MAX_QUERY_TURNS = 3

_NO_AUTHORITY = AuthorityFlags()


@dataclass(frozen=True)
class MeetingTurn:
    """One time-aligned transcript turn (text stays local; never logged)."""

    turn_id: str
    text: str
    ended_at: datetime


@dataclass(frozen=True)
class MeetingBundleRequest:
    meeting_id: str
    now: datetime
    agenda: str = ""
    resolution: MeetingContextResolution | None = None
    recent_turns: Sequence[MeetingTurn] = ()
    selected_cap: int = DEFAULT_SELECTED_CAP
    retrieval_k: int = DEFAULT_RETRIEVAL_K


@dataclass(frozen=True)
class MeetingBundleResult:
    bundle: ContextBundle
    receipt: BundleReceipt
    #: The ranked hits the bundle selected, in rank order (their text stays in process).
    selected_hits: tuple[RetrievalHit, ...] = ()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _reference_terms_and_exclusions(
    resolution: MeetingContextResolution | None,
) -> tuple[list[str], str | None, list[ExcludedItem]]:
    """Only resolved references shape the query or the scope; the rest are
    excluded with their state as the reason, never guessed into scope."""
    terms: list[str] = []
    project: str | None = None
    excluded: list[ExcludedItem] = []
    if resolution is None:
        return terms, project, excluded
    for index, ref in enumerate(resolution.references):
        if ref.state == "resolved":
            terms.append(ref.candidates[0].label or ref.surface_form)
            if ref.role == "project":
                project = ref.entity_id
            continue
        excluded.append(
            ExcludedItem(
                artifact_id=f"meeting-reference:{ref.role}:{index}",
                reason=(
                    f"{ref.role} reference is {ref.state}; not used to shape retrieval or scope "
                    f"({len(ref.candidates)} candidate(s))"
                ),
            )
        )
    return terms, project, excluded


def _turns_in_window(
    turns: Sequence[MeetingTurn], now: datetime
) -> tuple[list[MeetingTurn], list[ExcludedItem]]:
    cutoff = now - CONTEXT_REFRESH_INTERVAL
    fresh: list[MeetingTurn] = []
    excluded: list[ExcludedItem] = []
    for turn in turns:
        if _aware(turn.ended_at) < cutoff:
            excluded.append(
                ExcludedItem(
                    artifact_id=f"meeting-turn:{turn.turn_id}",
                    reason="turn ended outside the 120 s context refresh window",
                )
            )
        else:
            fresh.append(turn)
    fresh.sort(key=lambda t: _aware(t.ended_at))
    return fresh[-MAX_QUERY_TURNS:], excluded


def assemble_meeting_bundle(request: MeetingBundleRequest) -> MeetingBundleResult:
    """Build one meeting-scoped bundle through the production retrieval path."""
    now = _aware(request.now)
    terms, project, excluded = _reference_terms_and_exclusions(request.resolution)
    turns, turn_exclusions = _turns_in_window(request.recent_turns, now)
    excluded.extend(turn_exclusions)

    query = " ".join(
        part.strip() for part in [request.agenda, *terms, *(t.text for t in turns)] if part and part.strip()
    )
    response = retrieve(
        RetrievalRequest(
            query=query,
            k=request.retrieval_k,
            trace_id=f"meeting:{request.meeting_id}:{now.isoformat()}",
        )
    )
    cap = max(request.selected_cap, 0)
    selected_hits = tuple(response.hits[:cap])
    selected = [hit.object_id for hit in selected_hits]
    excluded.extend(
        ExcludedItem(
            artifact_id=hit.object_id,
            reason=f"ranked below the meeting selection cap ({cap})",
        )
        for hit in response.hits[cap:]
    )
    result, receipt = emit_bundle_from_response(
        response,
        selected_ids=selected,
        excluded=excluded,
        scope=BundleScope(project=project),
    )
    bundle = result.bundle.model_copy(
        update={
            "created_at": now,
            "trigger": BundleTrigger(type=MEETING_TRIGGER_TYPE, source=request.meeting_id),
            "authority": result.bundle.authority.model_copy(update={"may_write": False, "may_propose": False}),
            "expiry": ExpiryPosture(
                stale_after=now + CONTEXT_REFRESH_INTERVAL,
                reason=(
                    "meeting context must be refreshed every 120 s (D4); after stale_after the "
                    "bundle is inspectable for audit but carries no current authority"
                ),
            ),
        }
    )
    return MeetingBundleResult(bundle=bundle, receipt=receipt, selected_hits=selected_hits)


def is_current(bundle: ContextBundle, now: datetime) -> bool:
    stale_after = bundle.expiry.stale_after
    return stale_after is not None and _aware(now) < _aware(stale_after)


def authority_at(bundle: ContextBundle, now: datetime) -> AuthorityFlags:
    """The bundle's authority at ``now``: none once it is past ``stale_after``
    (or has no expiry), and never write authority."""
    if not is_current(bundle, now):
        return _NO_AUTHORITY.model_copy()
    return bundle.authority.model_copy(update={"may_write": False})


__all__ = [
    "CONTEXT_REFRESH_INTERVAL",
    "MeetingBundleRequest",
    "MeetingBundleResult",
    "MeetingTurn",
    "assemble_meeting_bundle",
    "authority_at",
    "is_current",
]
