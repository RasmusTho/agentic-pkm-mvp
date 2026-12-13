"""Meeting context quality metrics (MCA-S7, #6707).

Records latency and freshness against the owner-set v1 limits (decision D4,
``docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Latency and freshness bounds``)
and counts fallback events when a capability or provider is unavailable.

Privacy posture: operational metadata only. No method accepts transcript text,
card text, names, or free-text reasons; a fallback error is reduced to its
exception type name. Changing that requires an explicit contract update
(``README.md :: Capability reuse and ownership``).

Each ``record_*`` call returns a typed receipt, updates the in-process counts,
emits one structured log record, and feeds the opt-in Prometheus metrics
(observable only where a ``/metrics`` endpoint is enabled).
"""

from __future__ import annotations

import logging
import threading
from collections import Counter as _Tally
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from prometheus_client import Counter, Histogram

logger = logging.getLogger(__name__)

# Owner decision D4.
CARD_LATENCY_LIMIT = timedelta(seconds=20)
CONTEXT_REFRESH_LIMIT = timedelta(seconds=120)
TOPIC_STALE_LIMIT = timedelta(seconds=60)

MetricName = Literal["card_latency", "context_refresh_interval", "topic_stale_withdrawal"]
Capability = Literal["capture", "asr", "identity_resolution", "retrieval", "context_bundle", "reasoning"]
FallbackKind = Literal["unavailable", "timeout", "error"]

_LIMITS: dict[MetricName, timedelta] = {
    "card_latency": CARD_LATENCY_LIMIT,
    "context_refresh_interval": CONTEXT_REFRESH_LIMIT,
    "topic_stale_withdrawal": TOPIC_STALE_LIMIT,
}
_CAPABILITIES: frozenset[str] = frozenset(Capability.__args__)  # type: ignore[attr-defined]
_FALLBACK_KINDS: frozenset[str] = frozenset(FallbackKind.__args__)  # type: ignore[attr-defined]

MEETING_TIMING_SECONDS = Histogram(
    "pkm_meeting_timing_seconds",
    "Meeting context timing observations against the D4 limits.",
    ["metric"],
    buckets=(1, 5, 10, 20, 30, 60, 90, 120, 180, 300),
)
MEETING_LIMIT_MISSES = Counter(
    "pkm_meeting_limit_misses_total",
    "Meeting timing observations that exceeded their D4 limit.",
    ["metric"],
)
MEETING_FALLBACKS = Counter(
    "pkm_meeting_fallbacks_total",
    "Meeting assistance fallback events by capability and kind.",
    ["capability", "kind"],
)


class MeetingQualityError(ValueError):
    """Raised for an observation that cannot be recorded truthfully."""


@dataclass(frozen=True)
class TimingReceipt:
    meeting_id: str
    metric: MetricName
    observed_seconds: float
    limit_seconds: float
    within_limit: bool

    @property
    def outcome(self) -> Literal["live", "stale_or_withheld"]:
        """A card or context that misses its limit is never live guidance."""
        return "live" if self.within_limit else "stale_or_withheld"


@dataclass(frozen=True)
class FallbackReceipt:
    meeting_id: str
    capability: Capability
    kind: FallbackKind
    error_type: str | None
    count_for_capability: int


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class MeetingQualityRecorder:
    """Per-process recorder for one or more meetings (no transcript input)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._limit_misses: _Tally[str] = _Tally()
        self._observations: _Tally[str] = _Tally()
        self._fallbacks: _Tally[tuple[str, str]] = _Tally()

    # -- timing ---------------------------------------------------------------

    def _record_timing(self, meeting_id: str, metric: MetricName, start: datetime, end: datetime) -> TimingReceipt:
        elapsed = (_aware(end) - _aware(start)).total_seconds()
        if elapsed < 0:
            raise MeetingQualityError(f"{metric}: end precedes start")
        limit = _LIMITS[metric].total_seconds()
        receipt = TimingReceipt(meeting_id, metric, round(elapsed, 3), limit, elapsed <= limit)
        with self._lock:
            self._observations[metric] += 1
            if not receipt.within_limit:
                self._limit_misses[metric] += 1
        MEETING_TIMING_SECONDS.labels(metric=metric).observe(elapsed)
        if not receipt.within_limit:
            MEETING_LIMIT_MISSES.labels(metric=metric).inc()
        logger.info(
            "meeting_quality.timing",
            extra={
                "meeting_id": meeting_id,
                "metric": metric,
                "observed_seconds": receipt.observed_seconds,
                "limit_seconds": limit,
                "within_limit": receipt.within_limit,
                "outcome": receipt.outcome,
            },
        )
        return receipt

    def record_card_latency(self, meeting_id: str, *, utterance_ended_at: datetime, card_available_at: datetime) -> TimingReceipt:
        """Utterance end in the time-aligned transcript to first card availability (limit 20 s)."""
        return self._record_timing(meeting_id, "card_latency", utterance_ended_at, card_available_at)

    def record_context_refresh(self, meeting_id: str, *, previous_refresh_at: datetime, refreshed_at: datetime) -> TimingReceipt:
        """Interval between successful context bundle assemblies (limit 120 s)."""
        return self._record_timing(meeting_id, "context_refresh_interval", previous_refresh_at, refreshed_at)

    def record_topic_stale_withdrawal(self, meeting_id: str, *, moved_on_at: datetime, withdrawn_at: datetime) -> TimingReceipt:
        """Discussion moved on to the card being marked stale or withheld (limit 60 s)."""
        return self._record_timing(meeting_id, "topic_stale_withdrawal", moved_on_at, withdrawn_at)

    # -- fallback -------------------------------------------------------------

    def record_fallback(
        self,
        meeting_id: str,
        *,
        capability: Capability,
        kind: FallbackKind = "unavailable",
        error: BaseException | None = None,
    ) -> FallbackReceipt:
        """Count one fallback. Only the error's type name is kept, never its message."""
        if capability not in _CAPABILITIES:
            raise MeetingQualityError(f"unknown capability {capability!r}")
        if kind not in _FALLBACK_KINDS:
            raise MeetingQualityError(f"unknown fallback kind {kind!r}")
        error_type = type(error).__name__ if error is not None else None
        with self._lock:
            self._fallbacks[(capability, kind)] += 1
            count = sum(n for (cap, _), n in self._fallbacks.items() if cap == capability)
        MEETING_FALLBACKS.labels(capability=capability, kind=kind).inc()
        logger.info(
            "meeting_quality.fallback",
            extra={
                "meeting_id": meeting_id,
                "capability": capability,
                "fallback_kind": kind,
                "error_type": error_type,
                "count_for_capability": count,
            },
        )
        return FallbackReceipt(meeting_id, capability, kind, error_type, count)

    # -- readback -------------------------------------------------------------

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                "observations": dict(self._observations),
                "limit_misses": dict(self._limit_misses),
                "fallbacks": {f"{cap}:{kind}": n for (cap, kind), n in sorted(self._fallbacks.items())},
            }


__all__ = [
    "CARD_LATENCY_LIMIT",
    "CONTEXT_REFRESH_LIMIT",
    "TOPIC_STALE_LIMIT",
    "FallbackReceipt",
    "MeetingQualityError",
    "MeetingQualityRecorder",
    "TimingReceipt",
]
