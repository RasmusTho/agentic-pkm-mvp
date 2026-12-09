"""Audio pushed by a capture device instead of read from a local microphone (#6773).

The owner's Mac captures the meeting (feature #6772) and posts it to the hub in numbered WAV
segments. ``DeviceAudioInput`` implements the capture adapter's ``AudioInput`` protocol over those
segments, so the existing capture state machine, the segment runner, local ASR and cards run
unchanged: the controller's reader thread blocks in ``read`` until the device posts audio.

Segments are numbered by the device from 1. A repeated number is acknowledged again without being
captured twice; a number past the next expected one records the skipped numbers as gaps, because
that audio never reached the hub.
"""

from __future__ import annotations

import io
import queue
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass, field

from app.heimdal.desktop_audio_capture import CHANNELS, SAMPLE_RATE_HZ, SAMPLE_WIDTH_BYTES

#: The longest segment a device may post, in seconds (the hub cuts cards at ≤20 s segments).
MAX_SEGMENT_SECONDS = 20.0
MAX_SEGMENT_BYTES = int(MAX_SEGMENT_SECONDS * SAMPLE_RATE_HZ * CHANNELS * SAMPLE_WIDTH_BYTES) + 4096
#: The largest forward jump in segment numbers a device may make (about a day of 10 s segments).
MAX_SEQ_JUMP = 10_000


class DeviceSegmentRejected(ValueError):
    """A posted segment that is not 16 kHz mono 16-bit PCM WAV of at most 20 s."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def decode_segment(data: bytes) -> bytes:
    """The PCM frames of one posted WAV segment, or ``DeviceSegmentRejected``."""
    if len(data) > MAX_SEGMENT_BYTES:
        raise DeviceSegmentRejected("segment_too_long", "A segment may be at most 20 seconds.")
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            params = wav.getparams()
            frames = wav.readframes(params.nframes)
    except (wave.Error, EOFError) as exc:
        raise DeviceSegmentRejected("segment_not_wav", f"Not a readable WAV file: {exc}") from exc
    if (params.framerate, params.nchannels, params.sampwidth) != (
        SAMPLE_RATE_HZ,
        CHANNELS,
        SAMPLE_WIDTH_BYTES,
    ):
        raise DeviceSegmentRejected(
            "segment_format_unsupported",
            "Segments must be 16 kHz mono 16-bit PCM WAV.",
        )
    if params.nframes > MAX_SEGMENT_SECONDS * SAMPLE_RATE_HZ:
        raise DeviceSegmentRejected("segment_too_long", "A segment may be at most 20 seconds.")
    if not frames:
        raise DeviceSegmentRejected("segment_empty", "The segment holds no audio.")
    return frames


@dataclass
class DeviceAudioInput:
    """An ``AudioInput`` fed by a device's numbered segments.

    There is no reader thread: ``deliver`` puts one segment in the queue and runs one capture pump
    step in the posting request, so the segment is handed to the session (or refused) before the
    device gets its answer. A segment is acknowledged only once the capture took it, so a pause or
    stop racing the post can never acknowledge audio that was not captured. "Taken" means handed to
    the live session, not yet durable: the device keeps its copy until the meeting is finalized.
    """

    device_id: str
    source_label: str = ""
    _queue: queue.Queue[bytes] = field(default_factory=queue.Queue, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _delivery: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _open: bool = field(default=False, init=False)
    _last_seq: int = field(default=0, init=False)
    gaps: list[int] = field(default_factory=list, init=False)
    _gap_set: set[int] = field(default_factory=set, init=False, repr=False)

    @property
    def source_name(self) -> str:
        return self.source_label or f"Device {self.device_id}"

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def last_seq(self) -> int:
        return self._last_seq

    def open(self) -> None:
        with self._lock:
            self._open = True

    def close(self) -> None:
        with self._lock:
            self._open = False

    def read(self) -> bytes:
        # Only called by the pump step inside ``deliver``, which queued a segment first.
        return self._queue.get()

    def _clear(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def close_out(self, last_seq: int, on_gap: Callable[[int], None]) -> None:
        """Record the segments after the last one taken, up to the device's ``last_seq``, as missing.

        Called on stop; ``on_gap(count)`` spends their slots before the session closes.
        """
        with self._delivery:
            if last_seq <= self._last_seq:
                return
            if last_seq - self._last_seq > MAX_SEQ_JUMP:
                raise DeviceSegmentRejected(
                    "segment_seq_jump", "The segment number jumps too far ahead."
                )
            skipped = range(self._last_seq + 1, last_seq + 1)
            on_gap(len(skipped))
            self.gaps.extend(skipped)
            self._gap_set.update(skipped)
            self._last_seq = last_seq

    def deliver(
        self,
        seq: int,
        pcm: bytes,
        pump: Callable[[], int],
        on_gap: Callable[[int], None] | None = None,
    ) -> str:
        """Capture one segment through ``pump`` (one capture step). ``accepted`` or ``duplicate``.

        When numbers were skipped, ``on_gap(count)`` is called just before the pump step, so the
        session records the missing audio in order and finalization never reads as complete; it is
        withdrawn with ``on_gap(0)`` when the step captured nothing.

        Raises ``DeviceSegmentRejected`` when the meeting is not recording, when the segment's slot
        was already passed over (a gap), or on a runaway number: that audio is not captured.
        """
        if seq < 1:
            raise DeviceSegmentRejected("segment_seq_invalid", "Segments are numbered from 1.")
        with self._delivery:
            if seq in self._gap_set:
                # Its slot was already passed over: it can no longer be captured in order.
                raise DeviceSegmentRejected(
                    "segment_gap_closed", "This segment's place in the meeting has passed."
                )
            if seq <= self._last_seq:
                return "duplicate"
            if seq - self._last_seq > MAX_SEQ_JUMP:
                raise DeviceSegmentRejected(
                    "segment_seq_jump", "The segment number jumps too far ahead."
                )
            if not self._open:
                raise DeviceSegmentRejected(
                    "capture_not_recording", "The meeting is not recording."
                )
            skipped = range(self._last_seq + 1, seq)
            if skipped and on_gap is not None:
                on_gap(len(skipped))
            self._clear()
            self._queue.put(pcm)
            delivered = 0
            try:
                delivered = pump()
            finally:
                self._clear()
                if delivered != 1 and skipped and on_gap is not None:
                    on_gap(0)
            if delivered != 1:
                raise DeviceSegmentRejected(
                    "capture_not_recording", "The meeting is not recording."
                )
            self.gaps.extend(skipped)
            self._gap_set.update(skipped)
            self._last_seq = seq
        return "accepted"


__all__ = [
    "DeviceAudioInput",
    "DeviceSegmentRejected",
    "MAX_SEGMENT_BYTES",
    "MAX_SEGMENT_SECONDS",
    "MAX_SEQ_JUMP",
    "decode_segment",
]
