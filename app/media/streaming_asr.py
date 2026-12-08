"""Local streaming ASR adapter for live meetings (MCA-S4, issue #6703).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/STREAM_LOCAL_ASR_SEGMENTS.md``. This is an
Integration Fabric adapter, not a cognitive capability: it turns a local ASR engine's streaming
events into one typed segment shape that later meeting slices consume.

The streaming segment contract:

- Every segment carries ``start_s``/``end_s`` (seconds from session start), ``text``, a
  ``confidence`` in ``[0, 1]`` (``None`` when the engine gives no score; never invented) and a
  ``speaker`` label. An unattributed segment keeps :data:`UNKNOWN_SPEAKER`; the adapter never
  substitutes a default label such as ``spk_0``.
- **Time-aligned and monotonic.** Within a stream, final segments are numbered ``0, 1, 2, ...`` and
  never start before the previous final ended or end before they start. An engine event that
  breaks this order fails loud with :class:`AsrSegmentOrderError`; the adapter does not reorder
  or drop it, because downstream cards cite transcript spans by time.
- **Partial text is provisional.** A partial (interim) hypothesis is emitted with
  ``provisional=True`` and no sequence number, for live display only. It is a disposable
  projection: :class:`FinalTranscript` accepts only final segments and refuses a provisional one,
  so partial text can never become the stored transcript.
- **Local-only (owner decision D2).** :func:`resolve_streaming_asr_engine` binds only the local
  engine. Any other configured provider is refused with :class:`RemoteAsrNotConfiguredError`;
  there is no remote ASR code path to fall into.

Live audio arrives from the desktop capture slice (S3, #6705); until then, recorded fixtures drive
the adapter through :class:`RecordedAsrEngine`. The final transcript as a durable artifact is a later
slice; this module persists nothing.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

#: The speaker label for a segment no speaker is attributed to.
UNKNOWN_SPEAKER = "unknown"

#: Environment variable naming the meeting ASR provider. Unset or ``local`` binds the local engine.
MEETING_ASR_PROVIDER_ENV = "MEETING_ASR_PROVIDER"
LOCAL_PROVIDER = "local"


class AsrSegmentOrderError(ValueError):
    """An engine event is not time-aligned or not in monotonic order."""


class ProvisionalTextError(ValueError):
    """Provisional (partial) text was offered where only final segments are allowed."""


class RemoteAsrNotConfiguredError(RuntimeError):
    """A non-local ASR provider was requested; v1 binds local ASR only (D2)."""


@dataclass(frozen=True)
class StreamingAsrSegment:
    """One streaming ASR segment. ``seq`` is set only for final segments."""

    start_s: float
    end_s: float
    text: str
    confidence: float | None
    speaker: str
    provisional: bool
    seq: int | None


@dataclass(frozen=True)
class AudioChunk:
    """A chunk of session audio: a local wav file and its offset from session start."""

    wav_path: Path
    offset_s: float


class StreamingAsrEngine(Protocol):
    """Local engine seam: yields raw events for the audio it is given.

    Each event is a mapping with ``start``, ``end``, ``text``, ``is_final`` and optionally
    ``confidence`` (0..1), ``avg_logprob``/``no_speech_prob`` (Whisper scores) and ``speaker``.
    Times are seconds from session start.
    """

    def events(self, audio: Iterable[Any]) -> Iterator[Mapping[str, Any]]: ...


class RecordedAsrEngine:
    """Replays the events a local engine produced for a recorded audio fixture."""

    def __init__(self, events: Sequence[Mapping[str, Any]]) -> None:
        self._events = tuple(dict(event) for event in events)

    @classmethod
    def from_file(cls, path: Path | str) -> RecordedAsrEngine:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data["events"])

    def events(self, audio: Iterable[Any] = ()) -> Iterator[Mapping[str, Any]]:
        yield from self._events


class LocalWhisperChunkEngine:
    """Production local engine: transcribes each wav chunk with the shared faster-whisper engine.

    Chunked transcription yields final segments only. Times are shifted by the chunk offset. The
    shared engine (``app.media.transcribe.run_asr``) is in-process and local; it is never a remote
    service.
    """

    def __init__(self, run_asr: Callable[[Path], Mapping[str, Any]] | None = None) -> None:
        if run_asr is None:
            from app.media.transcribe import run_asr as shared_run_asr

            run_asr = shared_run_asr
        self._run_asr = run_asr

    def events(self, audio: Iterable[AudioChunk]) -> Iterator[Mapping[str, Any]]:
        for chunk in audio:
            output = self._run_asr(chunk.wav_path)
            for raw in output.get("segments") or []:
                event = dict(raw)
                event["start"] = float(raw.get("start", 0.0)) + chunk.offset_s
                event["end"] = float(raw.get("end", 0.0)) + chunk.offset_s
                event["is_final"] = True
                yield event


def resolve_streaming_asr_engine(
    env: Mapping[str, str] | None = None,
    *,
    local_engine: StreamingAsrEngine | None = None,
) -> StreamingAsrEngine:
    """Bind the meeting ASR engine. Only the local engine is bindable in v1 (D2)."""
    values = os.environ if env is None else env
    provider = (values.get(MEETING_ASR_PROVIDER_ENV) or LOCAL_PROVIDER).strip().lower()
    if provider != LOCAL_PROVIDER:
        raise RemoteAsrNotConfiguredError(
            f"meeting ASR provider {provider!r} is not available: v1 is local-only (D2)"
        )
    return local_engine if local_engine is not None else LocalWhisperChunkEngine()


def _confidence(event: Mapping[str, Any]) -> float | None:
    value = event.get("confidence")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, min(1.0, float(value)))
    avg_logprob = event.get("avg_logprob")
    if isinstance(avg_logprob, (int, float)) and not isinstance(avg_logprob, bool):
        score = max(0.0, min(1.0, 1.0 + float(avg_logprob)))
        no_speech = event.get("no_speech_prob")
        if isinstance(no_speech, (int, float)) and not isinstance(no_speech, bool):
            score = max(0.0, score * (1.0 - float(no_speech)))
        return score
    return None


def _speaker(event: Mapping[str, Any]) -> str:
    value = event.get("speaker")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return UNKNOWN_SPEAKER


class StreamingAsrAdapter:
    """Turns local engine events into ordered, typed streaming segments."""

    def __init__(self, engine: StreamingAsrEngine) -> None:
        self._engine = engine

    def stream(self, audio: Iterable[Any] = ()) -> Iterator[StreamingAsrSegment]:
        """Yield partial and final segments in arrival order; finals are checked for order."""
        next_seq = 0
        last_final_end = 0.0
        for event in self._engine.events(audio):
            try:
                start = float(event["start"])
                end = float(event["end"])
            except (KeyError, TypeError, ValueError) as exc:
                raise AsrSegmentOrderError("ASR event lacks a numeric start/end time") from exc
            if start < 0 or end < start:
                raise AsrSegmentOrderError(f"ASR event time span is invalid: {start}..{end}")
            final = bool(event.get("is_final", False))
            if final and start < last_final_end:
                raise AsrSegmentOrderError(
                    f"final ASR segment starts at {start} before the previous one ended "
                    f"at {last_final_end}"
                )
            yield StreamingAsrSegment(
                start_s=start,
                end_s=end,
                text=str(event.get("text") or "").strip(),
                confidence=_confidence(event),
                speaker=_speaker(event),
                provisional=not final,
                seq=next_seq if final else None,
            )
            if final:
                next_seq += 1
                last_final_end = end


@dataclass(frozen=True)
class FinalTranscript:
    """The final segments of one stream, in order. Provisional text is refused."""

    segments: tuple[StreamingAsrSegment, ...]

    def __post_init__(self) -> None:
        for expected_seq, segment in enumerate(self.segments):
            if segment.provisional or segment.seq is None:
                raise ProvisionalTextError("provisional ASR text cannot be part of a transcript")
            if segment.seq != expected_seq:
                raise AsrSegmentOrderError("final transcript segments must be contiguous in order")

    @classmethod
    def from_stream(cls, segments: Iterable[StreamingAsrSegment]) -> FinalTranscript:
        """Keep only final segments; partial hypotheses are discarded, never promoted."""
        return cls(tuple(segment for segment in segments if not segment.provisional))

    @property
    def text(self) -> str:
        return " ".join(segment.text for segment in self.segments if segment.text)


__all__ = [
    "MEETING_ASR_PROVIDER_ENV",
    "UNKNOWN_SPEAKER",
    "AsrSegmentOrderError",
    "AudioChunk",
    "FinalTranscript",
    "LocalWhisperChunkEngine",
    "ProvisionalTextError",
    "RecordedAsrEngine",
    "RemoteAsrNotConfiguredError",
    "StreamingAsrAdapter",
    "StreamingAsrSegment",
    "resolve_streaming_asr_engine",
]
