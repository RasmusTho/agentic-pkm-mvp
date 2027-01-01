"""Local desktop meeting session runner (issue #6768).

Wires the Meeting Context Assistance slices into one live session. Each piece below reuses an
existing slice entry point; the runner adds no storage and no second write path:

1. **Admit.** As the S3 capture sink (``DesktopAudioCapture(sink=session)``), the runner buffers
   captured PCM into WAV segments shorter than the 20-second card budget. It admits each one
   through the CDLM desktop admission seam (``media_ingress.admit_media_bytes`` with
   ``ingress_source=desktop`` and the canonical desktop capture id), which records the S5 ledger
   row. Desktop admission deliberately derives nothing, so the runner transcribes each admitted
   segment with the local-only S4 adapter (D2) and records the result through
   ``meeting_projection.record_desktop_derivation``.
2. **Refresh and route cards.** Each newly derived segment becomes a :class:`MeetingTurn`. The
   runner then refreshes the S6 meeting bundle, using the user-typed agenda (owner decision D7) and
   the recent turns. It publishes one source-linked card per selected hit to the S8 board that
   both sidecar hosts read. A card rests only on segments that were admitted and derived. A card
   that was not reselected is marked as moved on, so the board withholds it 60 s later (D4). The
   S7 recorder times every card and refresh.
   Audio the hub could not store (for example during a database outage) is kept in memory, within
   a bound, and stored under its own slot once a later segment is stored, or at close (#7175).
   Audio refused for a permanent reason, such as missing consent, is never kept.
3. **Stop and finalize.** :meth:`DesktopMeetingSession.close` flushes the buffer and closes the
   ledger session with its final sequence count. :meth:`DesktopMeetingSession.finalize` writes
   the finalized transcript to the vault through the existing finalization path. That write runs
   inside a governed, context-bound window, which the *host* opens for the exact transcript
   locator through the ``authorize`` callable; the runner never authorizes its own vault write.
   The S10 note draft then reads from that transcript.

Local-only (D2). Transcript text never reaches a log.
"""

from __future__ import annotations

import io
import logging
import tempfile
import threading
import wave
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.heimdal import (
    capture_adapter,
    media_ingress,
    meeting_finalization,
    meeting_ledger,
    meeting_projection,
)
from app.heimdal.consent_ledger import ConsentRefusedError
from app.heimdal.desktop_audio_capture import (
    CHANNELS,
    SAMPLE_RATE_HZ,
    SAMPLE_WIDTH_BYTES,
    CapturedAudio,
    CaptureState,
    CaptureStateChange,
)
from app.media.streaming_asr import (
    AudioChunk,
    StreamingAsrAdapter,
    StreamingAsrEngine,
    resolve_streaming_asr_engine,
)
from app.meeting_context.context_bundle import (
    MeetingBundleRequest,
    MeetingBundleResult,
    MeetingTurn,
    assemble_meeting_bundle,
)
from app.meeting_context.direct_question import hit_source_link
from app.meeting_context.sidecar_cards import SIDECAR_BOARD, SidecarCard, SidecarCardBoard
from app.observability.meeting_quality import MeetingQualityRecorder

logger = logging.getLogger(__name__)

#: Default segment length. Desktop admission refuses 20 s or more (the D4 card budget).
DEFAULT_SEGMENT_SECONDS = 10.0
MAX_SEGMENT_SECONDS = 19.0
#: Recent turns kept for the bundle; the bundle applies its own time window on top.
RECENT_TURN_CAP = 12
CARD_BODY_CHARS = 400
#: Audio waiting to be stored again, at most (more than an hour of 16 kHz mono 16-bit PCM).
MAX_WAITING_AUDIO_BYTES = 128 * 1024 * 1024
#: Waiting segments stored after one live segment, so catching up never holds back live cards.
RECOVERED_PER_SEGMENT = 3

BundleAssembler = Callable[[MeetingBundleRequest], MeetingBundleResult]
Authorize = Callable[[str], AbstractContextManager[Any]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MeetingSessionError(RuntimeError):
    """The session runner was used out of order (for example, admitting after close)."""


@dataclass(frozen=True)
class MeetingMetadata:
    """What the user typed about the meeting (owner decision D7; no calendar source)."""

    title: str = ""
    agenda: str = ""

    @property
    def bundle_agenda(self) -> str:
        return " ".join(part.strip() for part in (self.title, self.agenda) if part.strip())


def _wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(CHANNELS)
        handle.setsampwidth(SAMPLE_WIDTH_BYTES)
        handle.setframerate(SAMPLE_RATE_HZ)
        handle.writeframes(pcm)
    return buffer.getvalue()


def _clamp(score: float) -> float:
    return max(0.0, min(1.0, float(score)))


@dataclass(frozen=True)
class _WaitingSegment:
    """A captured segment the hub could not store yet; its slot in the session is spent."""

    seq: int
    media: bytes
    captured_at: str
    duration_ms: int


def _caused_by(exc: BaseException, *kinds: type[BaseException]) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, kinds):
            return True
        cause = cause.__cause__
    return False


def _may_be_stored_later(exc: BaseException) -> bool:
    """False for a refusal that must stand: no consent, erased evidence or invalid audio."""
    return not _caused_by(
        exc, ConsentRefusedError, media_ingress.MediaEvidenceErasedError, ValueError
    )


class DesktopMeetingSession:
    """One live desktop meeting: admission sink, card routing, close and finalization."""

    def __init__(
        self,
        *,
        session_id: str,
        device_id: str,
        metadata: MeetingMetadata | None = None,
        board: SidecarCardBoard = SIDECAR_BOARD,
        quality: MeetingQualityRecorder | None = None,
        assemble: BundleAssembler = assemble_meeting_bundle,
        clock: Callable[[], datetime] = _utcnow,
        segment_seconds: float = DEFAULT_SEGMENT_SECONDS,
        trace_id: str = "",
        asr_engine: StreamingAsrEngine | None = None,
    ) -> None:
        if not 0 < segment_seconds <= MAX_SEGMENT_SECONDS:
            raise ValueError(f"segment length must be in (0, {MAX_SEGMENT_SECONDS}] seconds")
        self.session_id = session_id
        self.device_id = device_id
        self.metadata = metadata or MeetingMetadata()
        self._board = board
        self._quality = quality or MeetingQualityRecorder()
        self._assemble = assemble
        self._clock = clock
        self._segment_bytes = int(segment_seconds * SAMPLE_RATE_HZ) * CHANNELS * SAMPLE_WIDTH_BYTES
        self._trace_id = trace_id or f"desktop-meeting:{session_id}"
        self._lock = threading.RLock()
        self._buffer = bytearray()
        self._buffer_started_at: datetime | None = None
        self._last_chunk_at: datetime | None = None
        self._next_seq = 0
        self._turns: list[tuple[int, MeetingTurn]] = []
        self._last_refresh_at: datetime | None = None
        self._closed = False
        self._admitted = 0
        self._waiting: list[_WaitingSegment] = []
        self._lost = 0
        self._transcription_failing = False
        self._timed_cards: set[str] = set()
        # Local-only ASR (D2): the S4 engine binding refuses any non-local provider.
        self._asr = StreamingAsrAdapter(
            resolve_streaming_asr_engine(local_engine=asr_engine)
        )

    # -- the capture sink -------------------------------------------------------------------

    def __call__(self, chunk: CapturedAudio) -> None:
        """Take one captured chunk; admit a segment whenever the buffer reaches its length.

        Raising here tells the capture adapter that the sink could not take the chunk, which moves
        the capture to ``failed`` (S3 contract).
        """
        if chunk.session_id != self.session_id:
            raise MeetingSessionError("captured audio belongs to another session")
        with self._lock:
            if self._closed:
                raise MeetingSessionError("the meeting session is closed")
            if self._buffer_started_at is None:
                self._buffer_started_at = self._clock()
            self._last_chunk_at = self._clock()
            self._buffer.extend(chunk.pcm)
            while len(self._buffer) >= self._segment_bytes:
                pcm = bytes(self._buffer[: self._segment_bytes])
                del self._buffer[: self._segment_bytes]
                self._admit(pcm)
                self._buffer_started_at = self._clock() if self._buffer else None

    def on_capture_state(self, change: CaptureStateChange) -> None:
        """Capture listener: a pause, stop or failure flushes what was captured so far."""
        if change.current in (CaptureState.PAUSED, CaptureState.STOPPED, CaptureState.FAILED):
            self.flush()

    def mark_gap(self, slots: int) -> None:
        """Spend ``slots`` segment slots for device audio that never arrived.

        What was captured before the gap is flushed first, so the missing slots sit between the
        audio before and after it, and finalization reports them missing instead of complete.
        """
        if slots <= 0:
            return
        with self._lock:
            if self._closed:
                raise MeetingSessionError("the meeting session is closed")
            try:
                self.flush()
            finally:
                self._next_seq += slots

    def flush(self) -> None:
        with self._lock:
            if self._closed or not self._buffer:
                return
            pcm = bytes(self._buffer)
            self._buffer.clear()
            self._admit(pcm)
            self._buffer_started_at = None

    # -- admission and card routing ---------------------------------------------------------

    def _admit(self, pcm: bytes) -> None:
        seq = self._next_seq
        duration_ms = round(len(pcm) * 1000 / (SAMPLE_RATE_HZ * CHANNELS * SAMPLE_WIDTH_BYTES))
        if duration_ms <= 0:
            return
        segment = _WaitingSegment(
            seq=seq,
            media=_wav(pcm),
            captured_at=(self._buffer_started_at or self._clock()).isoformat(),
            duration_ms=duration_ms,
        )
        # Wall time the segment's last audio arrived (a chunk is delivered once it was read): the
        # D4 card latency bar is measured from here, so admission and local ASR count against it.
        audio_ended_at = self._last_chunk_at or self._clock()
        # The slot is spent even when nothing is stored, so the ledger's final count leaves a
        # visible gap: lost audio is never finalized as a complete meeting.
        self._next_seq = seq + 1
        try:
            self._store(segment)
        except Exception as exc:
            self._quality.record_fallback(
                self.session_id, capability="capture", kind="error", error=exc
            )
            waiting_bytes = sum(len(item.media) for item in self._waiting)
            if (
                not _may_be_stored_later(exc)
                or waiting_bytes + len(segment.media) > MAX_WAITING_AUDIO_BYTES
            ):
                self._lost += 1
                if _caused_by(exc, ConsentRefusedError):
                    # Withdrawn consent covers the waiting audio too, also if it is given again.
                    self._drop_waiting()
                raise
            self._waiting.append(segment)
            logger.warning(
                "desktop meeting segment %s was not stored; %s waiting", seq, len(self._waiting)
            )
            return
        try:
            self._derive(seq, segment.media)
            turn = self._derived_turn(seq, audio_ended_at)
            if turn is None:
                # Not derived (ASR failed or produced no speech): no card may rest on it.
                return
            self._turns.append((seq, turn))
            del self._turns[:-RECENT_TURN_CAP]
            self.refresh()
        finally:
            self._store_waiting(RECOVERED_PER_SEGMENT)

    def _store(self, segment: _WaitingSegment) -> None:
        """Store one segment in its slot. Repeating it for the same slot stores it once."""
        media_ingress.admit_media_bytes(
            segment.media,
            capture_id=media_ingress.desktop_segment_capture_id(
                self.device_id, self.session_id, segment.seq
            ),
            content_sha256=capture_adapter.compute_content_identity(segment.media),
            kind="audio",
            captured_at=segment.captured_at,
            device_id=self.device_id,
            schema_version=1,
            session_id=self.session_id,
            session_seq=segment.seq,
            trace_id=self._trace_id,
            ingress_source=meeting_ledger.SOURCE_DESKTOP,
            desktop_duration_ms=segment.duration_ms,
        )
        self._admitted += 1

    def _drop_waiting(self) -> None:
        self._lost += len(self._waiting)
        self._waiting.clear()

    def _store_waiting(self, limit: int) -> None:
        """Try up to ``limit`` waiting segments again; transcribe those stored, without cards."""
        for segment in self._waiting[:limit]:
            try:
                self._store(segment)
            except Exception as exc:  # noqa: BLE001 - it keeps waiting, or its slot stays a gap
                if _caused_by(exc, ConsentRefusedError):
                    logger.warning("desktop meeting consent refused; waiting audio is dropped")
                    self._drop_waiting()  # as for a live segment, all of it
                    return
                self._waiting.remove(segment)
                if _may_be_stored_later(exc):
                    self._waiting.append(segment)  # last, so it never blocks the others
                else:
                    self._lost += 1
                logger.warning("desktop meeting segment %s is still not stored", segment.seq)
                continue
            self._waiting.remove(segment)
            try:
                self._derive(segment.seq, segment.media)
            except Exception:  # noqa: BLE001 - the audio is stored; only its text is missing
                logger.warning(
                    "desktop meeting segment %s was stored late but not transcribed",
                    segment.seq,
                    exc_info=True,
                )

    def _derive(self, seq: int, media: bytes) -> None:
        """Transcribe one admitted segment locally and record it as the segment's derivation."""
        content_sha256 = capture_adapter.compute_content_identity(media)
        with tempfile.TemporaryDirectory(prefix="desktop-meeting-") as directory:
            wav_path = Path(directory) / f"segment-{seq}.wav"
            wav_path.write_bytes(media)
            try:
                finals = [
                    segment
                    for segment in self._asr.stream(
                        # Segment-relative times: the derivation is cached by content hash, so
                        # it must not carry this session's position (the CDLM path does the same).
                        [AudioChunk(wav_path=wav_path, offset_s=0.0)]
                    )
                    if not segment.provisional and segment.text
                ]
            except Exception as exc:
                self._transcription_failing = True
                self._quality.record_fallback(
                    self.session_id, capability="asr", kind="error", error=exc
                )
                meeting_projection.record_desktop_derivation(
                    session_id=self.session_id,
                    session_seq=seq,
                    content_sha256=content_sha256,
                    error=type(exc).__name__,
                )
                return
        self._transcription_failing = False
        meeting_projection.record_desktop_derivation(
            session_id=self.session_id,
            session_seq=seq,
            content_sha256=content_sha256,
            text=" ".join(segment.text for segment in finals),
            segments=[
                {"start": segment.start_s, "end": segment.end_s, "text": segment.text}
                for segment in finals
            ],
        )

    def _derived_turn(self, seq: int, audio_ended_at: datetime) -> MeetingTurn | None:
        projection = meeting_projection.build_projection(self.session_id)
        for row in projection["transcript"]:
            if row.get("seq") == seq and row.get("kind") == "segment":
                text = str(row.get("text") or "").strip()
                if text:
                    return MeetingTurn(
                        turn_id=f"{self.session_id}:{seq}", text=text, ended_at=audio_ended_at
                    )
        return None

    def refresh(self) -> tuple[SidecarCard, ...]:
        """Refresh the meeting context and publish cards for the selected hits."""
        with self._lock:
            if not self._turns:
                return ()
            now = self._clock()
            last_seq, last_turn = self._turns[-1]
            try:
                result = self._assemble(
                    MeetingBundleRequest(
                        meeting_id=self.session_id,
                        now=now,
                        agenda=self.metadata.bundle_agenda,
                        recent_turns=tuple(turn for _, turn in self._turns),
                    )
                )
            except Exception as exc:
                self._quality.record_fallback(
                    self.session_id, capability="context_bundle", kind="error", error=exc
                )
                return ()
            if self._last_refresh_at is not None:
                self._quality.record_context_refresh(
                    self.session_id, previous_refresh_at=self._last_refresh_at, refreshed_at=now
                )
            self._last_refresh_at = now

            # Cards become available only once assembly is done: retrieval time counts against D4.
            available_at = self._clock()
            published: list[SidecarCard] = []
            selected_ids: set[str] = set()
            for hit in result.selected_hits:
                link = hit_source_link(hit)
                if link is None:
                    continue
                card_id = f"{self.session_id}:{hit.object_id}"
                selected_ids.add(card_id)
                body = (hit.snippet or hit.text or "").strip()[:CARD_BODY_CHARS]
                score = _clamp(hit.score)
                # A source card quotes the user's own note, so its only uncertainty is relevance:
                # v1 uses the retrieval score for both bars (the board withholds below either).
                card = SidecarCard(
                    card_id=card_id,
                    meeting_id=self.session_id,
                    headline=link.label,
                    body=body,
                    kind="source",
                    sources=(link,),
                    confidence=score,
                    relevance=score,
                    utterance_ended_at=last_turn.ended_at,
                    available_at=available_at,
                    bundle_stale_after=result.bundle.expiry.stale_after,
                    segment_seqs=(last_seq,),
                )
                self._board.publish(card)
                if card_id not in self._timed_cards:
                    # One latency observation per card: a reselected card is not a new delivery.
                    self._timed_cards.add(card_id)
                    self._quality.record_card_latency(
                        self.session_id,
                        utterance_ended_at=last_turn.ended_at,
                        card_available_at=available_at,
                    )
                published.append(card)
            for card in self._board.cards_for(self.session_id):
                if card.card_id not in selected_ids and card.topic_moved_on_at is None:
                    self._board.publish(card.model_copy(update={"topic_moved_on_at": available_at}))
            return tuple(published)

    # -- stop and finalization --------------------------------------------------------------

    @property
    def admitted_segments(self) -> int:
        return self._admitted

    @property
    def waiting_segments(self) -> int:
        """Captured segments that are not stored yet and will be tried again."""
        return len(self._waiting)

    @property
    def lost_segments(self) -> int:
        """Captured segments that will never be stored; each is a gap in the transcript."""
        return self._lost

    @property
    def transcription_failing(self) -> bool:
        """Whether the latest transcription attempt failed; the audio itself is stored."""
        return self._transcription_failing

    def close(self) -> int:
        """Flush, store what still waits, then close the ledger session with its final count.

        The count covers every segment slot, including one whose admission failed, so the
        finalized transcript marks that audio as missing instead of reading as complete.
        """
        with self._lock:
            if self._closed:
                return self._next_seq
            try:
                self.flush()
            except Exception:  # noqa: BLE001 - the failed slot is already counted as a gap.
                logger.warning("desktop meeting final flush failed; the segment is left as a gap")
            self._store_waiting(len(self._waiting))
            meeting_ledger.close_meeting_session(
                session_id=self.session_id,
                final_seq_count=self._next_seq,
                desktop_device_id=self.device_id,
            )
            self._closed = True
            # A closed session takes no more audio: what still waits is a gap now.
            self._drop_waiting()
            return self._next_seq

    def transcript_locator(self, vault_root: Path) -> str:
        """The exact vault-relative transcript path a host must authorize before finalizing."""
        if not self._closed:
            raise MeetingSessionError("close the session before finalizing it")
        return meeting_finalization.prepare_desktop_finalization(
            self.session_id, desktop_device_id=self.device_id, vault_root=vault_root
        )

    def finalize(
        self, *, vault_root: Path, vault_binding_id: str, authorize: Authorize
    ) -> dict[str, Any]:
        """Finalize the closed session's transcript inside the host's governed write window."""
        locator = self.transcript_locator(vault_root)
        with authorize(locator):
            return meeting_finalization.finalize_session(
                self.session_id,
                trace_id=self._trace_id,
                vault_binding_id=vault_binding_id,
                desktop_device_id=self.device_id,
            )


__all__ = [
    "DEFAULT_SEGMENT_SECONDS",
    "MAX_SEGMENT_SECONDS",
    "DesktopMeetingSession",
    "MeetingMetadata",
    "MeetingSessionError",
]
