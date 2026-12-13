"""Local streaming ASR segments for live meetings (#6703)."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest

from app.media import streaming_asr
from app.media.streaming_asr import (
    UNKNOWN_SPEAKER,
    AsrSegmentOrderError,
    AudioChunk,
    FinalTranscript,
    LocalWhisperChunkEngine,
    ProvisionalTextError,
    RecordedAsrEngine,
    RemoteAsrNotConfiguredError,
    StreamingAsrAdapter,
    resolve_streaming_asr_engine,
)

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "meeting_asr"
    / ("recorded_standup.events.json")
)


def _recorded_segments():
    engine = resolve_streaming_asr_engine({}, local_engine=RecordedAsrEngine.from_file(FIXTURE))
    return list(StreamingAsrAdapter(engine).stream())


def test_segments_time_aligned() -> None:
    segments = _recorded_segments()
    finals = [segment for segment in segments if not segment.provisional]

    assert [segment.seq for segment in finals] == [0, 1, 2]
    previous_end = 0.0
    for segment in finals:
        assert 0.0 <= segment.start_s <= segment.end_s
        assert segment.start_s >= previous_end
        previous_end = segment.end_s
    assert [(s.start_s, s.end_s) for s in finals] == [(0.0, 2.4), (2.6, 5.0), (5.2, 7.9)]
    # Confidence is carried per segment: explicit, mapped from Whisper scores, or absent.
    assert finals[0].confidence == pytest.approx((1.0 - 0.12) * (1.0 - 0.02))
    assert finals[1].confidence == pytest.approx(0.88)
    assert all(0.0 <= (s.confidence or 0.0) <= 1.0 for s in segments)
    partial_without_score = [s for s in segments if s.text == "the budget lion"][0]
    assert partial_without_score.confidence is None

    # The production chunk engine shifts each chunk by its offset from session start.
    def fake_run_asr(path: Path) -> dict[str, Any]:
        return {"segments": [{"start": 0.0, "end": 1.5, "text": path.stem}]}

    chunked = list(
        StreamingAsrAdapter(LocalWhisperChunkEngine(run_asr=fake_run_asr)).stream(
            [AudioChunk(Path("a.wav"), 0.0), AudioChunk(Path("b.wav"), 30.0)]
        )
    )
    assert [(s.seq, s.start_s, s.end_s, s.text) for s in chunked] == [
        (0, 0.0, 1.5, "a"),
        (1, 30.0, 31.5, "b"),
    ]

    # Out-of-order or inverted engine output fails loud instead of being reordered.
    overlapping = RecordedAsrEngine(
        [
            {"start": 0.0, "end": 3.0, "text": "one", "is_final": True},
            {"start": 2.0, "end": 4.0, "text": "two", "is_final": True},
        ]
    )
    with pytest.raises(AsrSegmentOrderError):
        list(StreamingAsrAdapter(overlapping).stream())
    inverted = RecordedAsrEngine([{"start": 5.0, "end": 4.0, "text": "x", "is_final": True}])
    with pytest.raises(AsrSegmentOrderError):
        list(StreamingAsrAdapter(inverted).stream())


def test_unknown_speaker_preserved() -> None:
    segments = _recorded_segments()
    by_text = {segment.text: segment for segment in segments}

    assert by_text["Good morning, let's start with the roadmap."].speaker == "spk_A"
    assert by_text["The budget line is still open."].speaker == UNKNOWN_SPEAKER
    assert by_text["and then"].speaker == UNKNOWN_SPEAKER
    # Never defaulted to a diarization label or to the previous speaker.
    assert all(segment.speaker in {"spk_A", UNKNOWN_SPEAKER} for segment in segments)
    assert FinalTranscript.from_stream(segments).segments[1].speaker == UNKNOWN_SPEAKER


def test_partial_not_finalized() -> None:
    segments = _recorded_segments()
    partials = [segment for segment in segments if segment.provisional]

    assert [segment.text for segment in partials] == ["good morning", "the budget lion", "and then"]
    assert all(segment.seq is None for segment in partials)

    transcript = FinalTranscript.from_stream(segments)
    assert all(not segment.provisional for segment in transcript.segments)
    assert "lion" not in transcript.text
    assert "and then" not in transcript.text
    assert transcript.text == (
        "Good morning, let's start with the roadmap. The budget line is still open. "
        "I will send the draft on Friday."
    )
    # Provisional text cannot be stored as the final transcript, even when offered directly.
    with pytest.raises(ProvisionalTextError):
        FinalTranscript(segments=(partials[0],))


def test_remote_asr_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("streaming ASR must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.delenv(streaming_asr.MEETING_ASR_PROVIDER_ENV, raising=False)

    # Default binding is the in-process local engine.
    assert isinstance(resolve_streaming_asr_engine(), LocalWhisperChunkEngine)
    assert isinstance(
        resolve_streaming_asr_engine({"MEETING_ASR_PROVIDER": "local"}), LocalWhisperChunkEngine
    )
    # A full fixture run completes without any network call.
    assert len(_recorded_segments()) == 6

    # Any remote provider is refused rather than silently reached.
    for provider in ("openai", "remote", "https://asr.example.invalid"):
        monkeypatch.setenv(streaming_asr.MEETING_ASR_PROVIDER_ENV, provider)
        with pytest.raises(RemoteAsrNotConfiguredError):
            resolve_streaming_asr_engine()
