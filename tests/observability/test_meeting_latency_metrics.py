"""Meeting context quality metrics against the D4 limits (#6707)."""

from __future__ import annotations

import inspect
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY

from app.meeting_context.context_bundle import CONTEXT_REFRESH_INTERVAL
from app.observability import meeting_quality
from app.observability.meeting_quality import (
    CARD_LATENCY_LIMIT,
    CONTEXT_REFRESH_LIMIT,
    TOPIC_STALE_LIMIT,
    MeetingQualityError,
    MeetingQualityRecorder,
)

T0 = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
TRANSCRIPT = "vi borde flytta lanseringen av Orion till mars"


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_latency_recorded() -> None:
    assert (CARD_LATENCY_LIMIT, CONTEXT_REFRESH_LIMIT, TOPIC_STALE_LIMIT) == (
        timedelta(seconds=20),
        timedelta(seconds=120),
        timedelta(seconds=60),
    )
    # The bundle profile's refresh bound and this metric's limit are the same D4 value.
    assert CONTEXT_REFRESH_LIMIT == CONTEXT_REFRESH_INTERVAL

    recorder = MeetingQualityRecorder()
    misses_before = _sample("pkm_meeting_limit_misses_total", {"metric": "card_latency"})
    count_before = _sample("pkm_meeting_timing_seconds_count", {"metric": "card_latency"})

    on_time = recorder.record_card_latency("mtg-1", utterance_ended_at=T0, card_available_at=T0 + timedelta(seconds=12))
    assert (on_time.observed_seconds, on_time.limit_seconds, on_time.within_limit, on_time.outcome) == (
        12.0, 20.0, True, "live"
    )
    late = recorder.record_card_latency("mtg-1", utterance_ended_at=T0, card_available_at=T0 + timedelta(seconds=25))
    assert late.within_limit is False
    assert late.outcome == "stale_or_withheld"

    refresh = recorder.record_context_refresh(
        "mtg-1", previous_refresh_at=T0, refreshed_at=T0 + timedelta(seconds=130)
    )
    assert (refresh.metric, refresh.limit_seconds, refresh.within_limit) == ("context_refresh_interval", 120.0, False)
    stale = recorder.record_topic_stale_withdrawal(
        "mtg-1", moved_on_at=T0, withdrawn_at=T0 + timedelta(seconds=60)
    )
    assert (stale.limit_seconds, stale.within_limit) == (60.0, True)

    assert recorder.snapshot()["observations"] == {
        "card_latency": 2,
        "context_refresh_interval": 1,
        "topic_stale_withdrawal": 1,
    }
    assert recorder.snapshot()["limit_misses"] == {"card_latency": 1, "context_refresh_interval": 1}
    assert _sample("pkm_meeting_limit_misses_total", {"metric": "card_latency"}) == misses_before + 1
    assert _sample("pkm_meeting_timing_seconds_count", {"metric": "card_latency"}) == count_before + 2

    with pytest.raises(MeetingQualityError):
        recorder.record_card_latency("mtg-1", utterance_ended_at=T0, card_available_at=T0 - timedelta(seconds=1))


def test_no_transcript_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    # No recording entry point accepts transcript or card text.
    for name in ("record_card_latency", "record_context_refresh", "record_topic_stale_withdrawal", "record_fallback"):
        params = set(inspect.signature(getattr(MeetingQualityRecorder, name)).parameters)
        assert not params & {"text", "transcript", "utterance", "card_text", "reason", "detail", "message"}

    caplog.set_level(logging.DEBUG, logger=meeting_quality.__name__)
    recorder = MeetingQualityRecorder()
    recorder.record_card_latency("mtg-2", utterance_ended_at=T0, card_available_at=T0 + timedelta(seconds=5))
    # An error whose message carries transcript text is reduced to its type name.
    receipt = recorder.record_fallback("mtg-2", capability="asr", kind="error", error=RuntimeError(TRANSCRIPT))
    assert receipt.error_type == "RuntimeError"

    assert len(caplog.records) == 2
    for record in caplog.records:
        rendered = json.dumps(record.__dict__, default=str)
        assert TRANSCRIPT not in rendered
        assert "Orion" not in rendered
        assert record.getMessage() in {"meeting_quality.timing", "meeting_quality.fallback"}


def test_fallback_counted() -> None:
    recorder = MeetingQualityRecorder()
    before = _sample("pkm_meeting_fallbacks_total", {"capability": "retrieval", "kind": "unavailable"})

    first = recorder.record_fallback("mtg-3", capability="retrieval")
    second = recorder.record_fallback("mtg-3", capability="retrieval", kind="timeout", error=TimeoutError())
    recorder.record_fallback("mtg-3", capability="identity_resolution")

    assert (first.count_for_capability, second.count_for_capability) == (1, 2)
    assert second.error_type == "TimeoutError"
    assert recorder.snapshot()["fallbacks"] == {
        "identity_resolution:unavailable": 1,
        "retrieval:timeout": 1,
        "retrieval:unavailable": 1,
    }
    assert _sample("pkm_meeting_fallbacks_total", {"capability": "retrieval", "kind": "unavailable"}) == before + 1

    with pytest.raises(MeetingQualityError):
        recorder.record_fallback("mtg-3", capability="calendar")  # type: ignore[arg-type]
    with pytest.raises(MeetingQualityError):
        recorder.record_fallback("mtg-3", capability="asr", kind="degraded")  # type: ignore[arg-type]
