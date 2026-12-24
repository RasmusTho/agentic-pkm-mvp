"""Local desktop audio capture adapter for live meetings (MCA-S3, issue #6705).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/CAPTURE_DESKTOP_AUDIO_SESSION.md``. This is an
Integration Fabric adapter: it reads local microphone audio while an Agent/Orchestration capture
session says so, and hands each chunk to a sink. It persists nothing itself; durable raw audio goes
through the meeting ledger's admission seam (S5), which the sink owns.

The capture session contract:

- **Explicit start only.** Nothing opens the input until :meth:`DesktopAudioCapture.start` is
  called with an explicit user start. ``start`` first runs the production start command
  (``app.heimdal.desktop_capture_start.start_desktop_meeting_capture``): the S2 consent gate,
  the durable acknowledgement receipt, then the desktop ledger session. A refused gate raises
  ``CaptureStartRefused`` and the input is never opened.
- **Pause and stop end capture.** Both close the audio input before the state changes, so the
  surface never shows paused or stopped while the device is still being read. Every transition
  emits one :class:`CaptureStateChange` to subscribed listeners.
- **Visible state and input source.** :meth:`DesktopAudioCapture.status` returns a
  :class:`CaptureStatus` with the state, a ``recording`` flag, the input source name and the
  controls the surface may offer (pause/resume/stop).
- **Failure is never active.** An input that cannot open, ends, errors while read, or whose chunk
  the sink cannot take moves the session to ``failed``: ``recording`` is false and the error is
  named. Only the ``recording`` state reports ``recording=True``.
- **Local-only, no output (owner decision D2).** The live input reads a local device through a
  local ``ffmpeg`` process. The adapter has no audio output and no path that speaks into or
  injects anything into the meeting.

Chunk offsets are captured-audio time: seconds of audio read since the session started. A pause
does not advance it, so ASR times stay aligned with the audio actually captured.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from app.governance.meeting_capture_gate import CaptureStartRequest
from app.heimdal.desktop_capture_start import (
    CaptureStartResult,
    start_desktop_meeting_capture,
)

logger = logging.getLogger(__name__)

#: ffmpeg stderr kept while capturing (KD-3AC6E8E1E061): a bounded tail, the rest is discarded.
_STDERR_TAIL_LINES = 20
_STDERR_LINE_BYTES = 500

#: Audio format the live input produces and the ASR adapter expects: 16 kHz mono s16le PCM.
SAMPLE_RATE_HZ = 16_000
CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
#: Default chunk length handed to the sink.
DEFAULT_CHUNK_SECONDS = 1.0


class CaptureState(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PAUSED = "paused"
    STOPPED = "stopped"
    FAILED = "failed"


class CaptureControlError(RuntimeError):
    """A control command is not valid in the current capture state."""


class AudioInputError(RuntimeError):
    """The local audio input cannot open, ended, or failed while read."""


class AudioInput(Protocol):
    """A local audio input device. ``read`` returns PCM bytes; empty bytes means the input ended."""

    @property
    def source_name(self) -> str: ...

    def open(self) -> None: ...

    def read(self) -> bytes: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class CapturedAudio:
    """One chunk of captured PCM audio and its captured-audio offset from session start."""

    session_id: str
    offset_s: float
    pcm: bytes
    sample_rate_hz: int = SAMPLE_RATE_HZ
    channels: int = CHANNELS


@dataclass(frozen=True)
class CaptureStateChange:
    session_id: str | None
    previous: CaptureState
    current: CaptureState
    reason: str
    at: datetime
    input_source: str
    error: str | None = None


_CONTROLS: dict[CaptureState, tuple[str, ...]] = {
    CaptureState.IDLE: ("start",),
    CaptureState.RECORDING: ("pause", "stop"),
    CaptureState.PAUSED: ("resume", "stop"),
    CaptureState.STOPPED: (),
    CaptureState.FAILED: ("stop",),
}


@dataclass(frozen=True)
class CaptureStatus:
    """What the surface shows: whether the user is being recorded, and from which input."""

    session_id: str | None
    state: CaptureState
    input_source: str
    changed_at: datetime
    error: str | None = None
    controls: tuple[str, ...] = field(default=())

    @property
    def recording(self) -> bool:
        return self.state is CaptureState.RECORDING

    def as_surface(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state.value,
            "recording": self.recording,
            "input_source": self.input_source,
            "changed_at": self.changed_at.isoformat(),
            "error": self.error,
            "controls": list(self.controls),
        }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _describe(exc: BaseException) -> str:
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


StartCommand = Callable[..., CaptureStartResult]
Listener = Callable[[CaptureStateChange], None]
Sink = Callable[[CapturedAudio], None]


class DesktopAudioCapture:
    """One desktop capture session: explicit start, pause/resume/stop, truthful status."""

    def __init__(
        self,
        audio_input: AudioInput,
        *,
        sink: Sink | None = None,
        vault_root: Path | None = None,
        start_command: StartCommand = start_desktop_meeting_capture,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._input = audio_input
        self._sink = sink
        self._vault_root = vault_root
        self._start_command = start_command
        self._clock = clock
        self._lock = threading.RLock()
        self._listeners: list[Listener] = []
        self._state = CaptureState.IDLE
        self._session_id: str | None = None
        self._error: str | None = None
        self._changed_at = clock()
        self._captured_bytes = 0
        # Bumped whenever the input is opened or closed, so a read that was in flight when a
        # control command closed the input cannot report its failure against the new state.
        self._generation = 0

    # -- surface ---------------------------------------------------------------------------

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def status(self) -> CaptureStatus:
        with self._lock:
            return CaptureStatus(
                session_id=self._session_id,
                state=self._state,
                input_source=self._input.source_name,
                changed_at=self._changed_at,
                error=self._error,
                controls=_CONTROLS[self._state],
            )

    # -- control commands -------------------------------------------------------------------

    def start(
        self,
        request: CaptureStartRequest,
        *,
        template_selection: dict[str, Any] | None = None,
        trace_id: str = "",
    ) -> CaptureStatus:
        """Run the S2 start command, then open the input. A refused gate opens nothing."""
        with self._lock:
            if self._state is not CaptureState.IDLE:
                raise CaptureControlError(f"cannot start capture in state {self._state.value}")
            self._start_command(
                request,
                template_selection=template_selection,
                trace_id=trace_id,
                vault_root=self._vault_root,
            )
            self._session_id = request.session_id
            self._open_input(reason="start")
            return self.status()

    def pause(self) -> CaptureStatus:
        with self._lock:
            self._require(CaptureState.RECORDING, "pause")
            if self._close_input(reason="pause"):
                self._transition(CaptureState.PAUSED, reason="pause")
            return self.status()

    def resume(self) -> CaptureStatus:
        with self._lock:
            self._require(CaptureState.PAUSED, "resume")
            self._open_input(reason="resume")
            return self.status()

    def stop(self) -> CaptureStatus:
        with self._lock:
            if self._state not in (CaptureState.RECORDING, CaptureState.PAUSED, CaptureState.FAILED):
                raise CaptureControlError(f"cannot stop capture in state {self._state.value}")
            if self._close_input(reason="stop"):
                self._transition(CaptureState.STOPPED, reason="stop")
            return self.status()

    # -- capture loop -----------------------------------------------------------------------

    def pump(self, max_chunks: int = 1) -> int:
        """Read up to ``max_chunks`` chunks while recording and hand them to the sink.

        Returns the number of chunks delivered. The blocking device read runs outside the lock so
        pause/stop stay responsive; a read that fails after a control command closed the input is
        ignored, because that command already set the truthful state.
        """
        delivered = 0
        for _ in range(max_chunks):
            with self._lock:
                if self._state is not CaptureState.RECORDING:
                    return delivered
                generation = self._generation
                session_id = self._session_id or ""
            try:
                pcm = self._input.read()
                if not pcm:
                    raise AudioInputError("audio input ended")
            except Exception as exc:  # noqa: BLE001 - any device failure means not recording
                self._fail_if_current(generation, reason="input_failed", exc=exc)
                return delivered
            with self._lock:
                if generation != self._generation or self._state is not CaptureState.RECORDING:
                    return delivered
                chunk = CapturedAudio(
                    session_id=session_id,
                    offset_s=self._captured_bytes / (SAMPLE_RATE_HZ * CHANNELS * SAMPLE_WIDTH_BYTES),
                    pcm=pcm,
                )
                self._captured_bytes += len(pcm)
                try:
                    if self._sink is not None:
                        self._sink(chunk)
                except Exception as exc:  # noqa: BLE001 - audio the sink cannot take is not captured
                    self._fail_if_current(generation, reason="sink_failed", exc=exc)
                    return delivered
            delivered += 1
        return delivered

    def run(self, should_continue: Callable[[], bool] = lambda: True) -> None:
        """Pump until the session leaves the recording state or ``should_continue`` is false."""
        while should_continue() and self.pump(max_chunks=1) == 1:
            pass

    # -- internals --------------------------------------------------------------------------

    def _require(self, state: CaptureState, command: str) -> None:
        if self._state is not state:
            raise CaptureControlError(f"cannot {command} capture in state {self._state.value}")

    def _open_input(self, *, reason: str) -> None:
        self._generation += 1
        try:
            self._input.open()
        except Exception as exc:  # noqa: BLE001 - an input that cannot open is not recording
            self._safe_close()
            self._transition(CaptureState.FAILED, reason=f"{reason}_failed", error=_describe(exc))
            return
        self._transition(CaptureState.RECORDING, reason=reason)

    def _close_input(self, *, reason: str) -> bool:
        """Close the input; on failure the session is ``failed`` (never paused/stopped while live).

        A failed session keeps its ``stop`` control until a close actually succeeds.
        """
        self._generation += 1
        try:
            self._input.close()
        except Exception as exc:  # noqa: BLE001
            self._transition(CaptureState.FAILED, reason=f"{reason}_failed", error=_describe(exc))
            return False
        return True

    def _safe_close(self) -> None:
        try:
            self._input.close()
        except Exception:  # noqa: BLE001 - already failing; the original error is what we report
            logger.warning("desktop audio input close failed after a capture failure", exc_info=True)

    def _fail_if_current(self, generation: int, *, reason: str, exc: BaseException) -> None:
        with self._lock:
            if generation != self._generation or self._state is not CaptureState.RECORDING:
                return
            self._generation += 1
            self._safe_close()
            self._transition(CaptureState.FAILED, reason=reason, error=_describe(exc))

    def _transition(self, state: CaptureState, *, reason: str, error: str | None = None) -> None:
        previous = self._state
        self._state = state
        self._error = error
        self._changed_at = self._clock()
        change = CaptureStateChange(
            session_id=self._session_id,
            previous=previous,
            current=state,
            reason=reason,
            at=self._changed_at,
            input_source=self._input.source_name,
            error=error,
        )
        logger.info(
            "desktop capture state %s -> %s (%s)", previous.value, state.value, reason
        )
        for listener in list(self._listeners):
            try:
                listener(change)
            except Exception:  # noqa: BLE001 - a surface listener never changes capture state
                logger.warning("desktop capture state listener failed", exc_info=True)


def _default_ffmpeg_input_args(device: str | None) -> tuple[list[str], str]:
    if sys.platform == "darwin":
        name = device or "default"
        return ["-f", "avfoundation", "-i", f":{name}"], f"avfoundation:{name}"
    name = device or "default"
    return ["-f", "pulse", "-i", name], f"pulse:{name}"


class FfmpegAudioInput:
    """Live local microphone input: a local ``ffmpeg`` process writing 16 kHz mono PCM to a pipe.

    ``argv`` overrides the whole command (tests use a local stand-in process). The process is
    local and its output is a pipe; nothing leaves the machine.
    """

    def __init__(
        self,
        *,
        device: str | None = None,
        ffmpeg: str = "ffmpeg",
        chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
        startup_grace_s: float = 0.5,
        argv: Sequence[str] | None = None,
        source_name: str | None = None,
    ) -> None:
        input_args, default_name = _default_ffmpeg_input_args(device)
        self._argv = list(argv) if argv is not None else [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            *input_args,
            "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE_HZ), "-f", "s16le", "-",
        ]
        self._source_name = source_name or default_name
        self._chunk_bytes = max(
            SAMPLE_WIDTH_BYTES, int(chunk_seconds * SAMPLE_RATE_HZ) * CHANNELS * SAMPLE_WIDTH_BYTES
        )
        self._startup_grace_s = startup_grace_s
        self._process: subprocess.Popen[bytes] | None = None
        self._stderr_tail: deque[bytes] = deque(maxlen=_STDERR_TAIL_LINES)
        self._stderr_thread: threading.Thread | None = None

    @property
    def source_name(self) -> str:
        return self._source_name

    def open(self) -> None:
        if self._process is not None:
            raise AudioInputError("audio input is already open")
        try:
            process = subprocess.Popen(
                self._argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as exc:
            raise AudioInputError(f"cannot start local audio capture: {exc}") from exc
        try:
            code = process.wait(timeout=self._startup_grace_s)
        except subprocess.TimeoutExpired:
            self._process = process
            # KD-3AC6E8E1E061: drain stderr for the process lifetime so a chatty ffmpeg never
            # fills the pipe and blocks capture; only a short tail is kept for diagnostics.
            self._stderr_tail.clear()
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr, args=(process,), name="ffmpeg-stderr-drain", daemon=True
            )
            self._stderr_thread.start()
            return
        stderr = (process.stderr.read() if process.stderr else b"").decode("utf-8", "replace")
        raise AudioInputError(f"local audio capture exited with {code}: {stderr.strip()[-300:]}")

    def _drain_stderr(self, process: subprocess.Popen[bytes]) -> None:
        stream = process.stderr
        if stream is None:
            return
        try:
            for line in iter(stream.readline, b""):
                self._stderr_tail.append(line[-_STDERR_LINE_BYTES:])
        except (OSError, ValueError):
            return  # the stream was closed by close()

    @property
    def stderr_tail(self) -> str:
        """The last few lines ffmpeg wrote to stderr (diagnostics only)."""
        return b"".join(self._stderr_tail).decode("utf-8", "replace")

    def read(self) -> bytes:
        process = self._process
        if process is None or process.stdout is None:
            raise AudioInputError("audio input is not open")
        buffer = bytearray()
        while len(buffer) < self._chunk_bytes:
            part = process.stdout.read(self._chunk_bytes - len(buffer))
            if not part:
                break
            buffer.extend(part)
        return bytes(buffer)

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired as exc:
                    # Keep the handle: the process may still be capturing, so a later close retries.
                    raise AudioInputError("local audio capture process did not exit") from exc
        self._process = None
        drain, self._stderr_thread = self._stderr_thread, None
        if drain is not None:
            drain.join(timeout=2.0)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


__all__ = [
    "AudioInput",
    "AudioInputError",
    "CaptureControlError",
    "CaptureState",
    "CaptureStateChange",
    "CaptureStatus",
    "CapturedAudio",
    "DesktopAudioCapture",
    "FfmpegAudioInput",
]
