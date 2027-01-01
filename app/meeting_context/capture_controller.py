"""Host control of one desktop meeting: start, pause, resume and stop (#6770).

The controller owns at most one live desktop meeting per process. It joins the S3 capture adapter
(``DesktopAudioCapture`` over the local ``FfmpegAudioInput``) to the #6768 session runner
(``DesktopMeetingSession``):

- **Start** runs the S2 gate through the capture adapter: explicit start plus the acknowledged
  notice hash. A device acknowledges the notice once (#6774, ``notice_acknowledgement``); later
  starts use that acknowledgement, so a start needs no form. A refused gate opens nothing.
- **Device-driven meetings** (#6773): a capture device (the owner's Mac, feature #6772) starts a
  meeting with its own ``DeviceAudioInput`` and posts numbered WAV segments through
  ``push_audio``; everything after the input (gate, runner, cards, stop, finalize) is shared.
- **Metadata** (#6774) is optional: an untitled meeting gets a dated default title, and title and
  agenda can be edited while the meeting runs and after it stops.
- **Processing off the capture lock** (KD-00A90743F170): the capture adapter calls its sink and
  listeners while holding its own lock, so the runner's admission, local ASR and card refresh run
  on one worker thread fed by a queue. Pause and stop then close the device at once.
- **Stop** stops the capture, waits for the queued audio and closes the ledger session. It needs
  no write authority and writes nothing to the vault, so the host can always turn the microphone
  off. **Finalize** then writes the transcript only inside the host's governed write window
  (``authorize``) for the meeting's own binding; without it nothing is written and finalize stays
  available. The controller never authorizes a write itself.
- **Unsaved meetings** (#7168): a closed meeting whose transcript is not saved never blocks the next
  start. It is set aside, listed in the status and saved later by its id, for its own binding only.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import uuid
from collections.abc import Callable
from datetime import datetime
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.governance.meeting_capture_gate import (
    NOTICE_TEXT,
    NOTICE_VERSION,
    CaptureStartRequest,
    NoticeLanguage,
    notice_sha256,
)
from app.heimdal.desktop_audio_capture import (
    AudioInput,
    CapturedAudio,
    CaptureState,
    CaptureStateChange,
    DesktopAudioCapture,
    FfmpegAudioInput,
)
from app.meeting_context.desktop_session import DesktopMeetingSession, MeetingMetadata
from app.meeting_context.device_audio import DeviceAudioInput, DeviceSegmentRejected
from app.meeting_context.notice_acknowledgement import (
    NoticeAcknowledgementMismatch,
    current_notice_acknowledgement,
    record_notice_acknowledgement,
)

logger = logging.getLogger(__name__)

#: Stable identity of this desktop capture device in the meeting ledger.
DESKTOP_DEVICE_ID_ENV = "HEIMDAL_DESKTOP_DEVICE_ID"
#: Optional ffmpeg input device (platform default when unset).
DESKTOP_AUDIO_DEVICE_ENV = "HEIMDAL_DESKTOP_AUDIO_DEVICE"
DEFAULT_DESKTOP_DEVICE_ID = "desktop-local"
#: How long stop waits for queued audio to be admitted before closing the session.
DRAIN_TIMEOUT_S = 120.0

Authorize = Callable[[str], AbstractContextManager[Any]]
InputFactory = Callable[[], AudioInput]
SessionFactory = Callable[..., DesktopMeetingSession]


class MeetingCaptureStartRequest(BaseModel):
    """The host's start command: explicit start and optional metadata (#6774).

    The notice language and hash are needed only on a device that has not yet acknowledged the
    current notice; the acknowledgement is then recorded for the device.
    """

    model_config = ConfigDict(extra="forbid")

    explicit_user_start: bool
    notice_language: Literal["sv", "en"] | None = None
    acknowledged_notice_sha256: str | None = Field(default=None, max_length=64)
    title: str = Field(default="", max_length=200)
    agenda: str = Field(default="", max_length=2000)


class MeetingMetadataUpdate(BaseModel):
    """Edited title and agenda for the current meeting (#6774)."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=200)
    agenda: str = Field(default="", max_length=2000)


def default_meeting_title(now: datetime | None = None) -> str:
    return f"Möte {(now or datetime.now()).strftime('%Y-%m-%d %H:%M')}"


class MeetingFinalizeRequest(BaseModel):
    """Which stopped meeting to save; the current one when no id is given."""

    model_config = ConfigDict(extra="forbid")

    meeting_id: str | None = Field(default=None, max_length=64)


class MeetingCaptureControlError(RuntimeError):
    """A control command that does not fit the current meeting state (HTTP 409)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def desktop_device_id() -> str:
    return (os.environ.get(DESKTOP_DEVICE_ID_ENV) or DEFAULT_DESKTOP_DEVICE_ID).strip()


def _default_input() -> AudioInput:
    return FfmpegAudioInput(device=os.environ.get(DESKTOP_AUDIO_DEVICE_ENV) or None)


def notice_payload() -> dict[str, Any]:
    """The owner-approved notice (D3) a host shows before start, with the hash it acknowledges."""
    return {
        "version": NOTICE_VERSION,
        "texts": {
            language: {"text": text, "sha256": notice_sha256(language)}  # type: ignore[arg-type]
            for language, text in NOTICE_TEXT.items()
        },
    }


class QueuedSessionSink:
    """Capture sink and listener that hand all session work to one worker thread.

    Chunks and state changes keep their order in one queue, so a pause flushes exactly the audio
    captured before it. The session itself keeps and retries audio it could not store (#7175).
    Any other failure in it is recorded and shown; the session has already spent that segment's
    slot, so finalization reports the gap.
    """

    def __init__(self, session: DesktopMeetingSession) -> None:
        self._session = session
        self._queue: queue.Queue[tuple[str, Any] | None] = queue.Queue()
        self.last_error: str | None = None
        self._worker = threading.Thread(
            target=self._work, name=f"meeting-session-{session.session_id}", daemon=True
        )
        self._worker.start()

    def __call__(self, chunk: CapturedAudio) -> None:
        self._queue.put(("chunk", chunk))

    def gap(self, slots: int) -> None:
        """Device audio is missing before the next chunk; ``0`` withdraws a pending gap."""
        self._queue.put(("gap", slots))

    def trailing_gap(self, slots: int) -> None:
        """Device audio is missing at the end of the meeting; spent before the stop closes it."""
        self._queue.put(("trailing_gap", slots))

    def on_capture_state(self, change: CaptureStateChange) -> None:
        self._queue.put(("state", change))

    def _work(self) -> None:
        pending_gap = 0  # applied just before the next chunk, so a withdrawn gap spends nothing
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                kind, value = item
                if kind == "gap":
                    pending_gap = int(value)
                elif kind == "trailing_gap":
                    self._session.mark_gap(int(value))
                elif kind == "chunk":
                    if pending_gap:
                        slots, pending_gap = pending_gap, 0
                        try:
                            self._session.mark_gap(slots)
                        except Exception as exc:  # noqa: BLE001 - the slots are spent; the chunk still counts
                            self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                            logger.warning("desktop meeting gap flush failed", exc_info=True)
                    self._session(value)
                else:
                    self._session.on_capture_state(value)
            except Exception as exc:  # noqa: BLE001 - shown in status; the slot is already a gap
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning("desktop meeting processing failed", exc_info=True)
            finally:
                self._queue.task_done()

    def wait_idle(self) -> None:
        self._queue.join()

    def drain(self, timeout: float = DRAIN_TIMEOUT_S) -> bool:
        """Process everything queued so far, then stop the worker. True when it finished."""
        self._queue.put(None)
        self._worker.join(timeout)
        return not self._worker.is_alive()


@dataclass
class _Meeting:
    session: DesktopMeetingSession
    capture: DesktopAudioCapture
    sink: QueuedSessionSink
    vault_root: Path
    vault_binding_id: str
    device_id: str = ""
    source: str = "desktop"
    audio_input: AudioInput | None = None
    pump: threading.Thread | None = None
    # Guards ``pump``: the reader thread decides to exit and clears it under this lock, so a
    # resume either sees the live reader or starts a new one, never neither.
    pump_lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False
    finalization: dict[str, Any] | None = None


class MeetingCaptureController:
    """At most one capturing meeting per process, controlled from the host."""

    def __init__(
        self,
        *,
        input_factory: InputFactory = _default_input,
        session_factory: SessionFactory = DesktopMeetingSession,
        device_id: Callable[[], str] = desktop_device_id,
        run_pump: bool = True,
    ) -> None:
        self._input_factory = input_factory
        self._session_factory = session_factory
        self._device_id = device_id
        self._run_pump = run_pump
        self._lock = threading.RLock()
        self._meeting: _Meeting | None = None
        #: Closed meetings that a later start set aside before their transcript was saved.
        self._unsaved: dict[str, _Meeting] = {}

    # -- read ------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        # No controller lock: a status read never waits for a stop that is draining ASR.
        meeting = self._meeting
        if meeting is None:
            return {
                "active": False,
                "state": CaptureState.IDLE.value,
                "unsaved_meetings": [],
                "controls": ["start"],
            }
        capture = meeting.capture.status()
        finalized = meeting.finalization is not None
        controls = list(capture.controls)
        if finalized:
            controls = ["start"]
        elif meeting.closed:
            # Write the transcript with the host's authority, now or after the next meeting.
            controls = ["finalize", "start"]
        elif capture.state is CaptureState.STOPPED:
            controls = ["stop"]  # the microphone is off; closing the session can be retried
        return {
            "active": not finalized,
            "meeting_id": meeting.session.session_id,
            "title": meeting.session.metadata.title,
            "agenda": meeting.session.metadata.agenda,
            "state": capture.state.value,
            "input_source": capture.input_source,
            "device_id": meeting.device_id,
            "source": meeting.source,
            "device_gaps": (
                list(meeting.audio_input.gaps)
                if isinstance(meeting.audio_input, DeviceAudioInput)
                else []
            ),
            "changed_at": capture.changed_at.isoformat(),
            "error": capture.error,
            "processing_error": meeting.sink.last_error,
            "admitted_segments": meeting.session.admitted_segments,
            "waiting_segments": meeting.session.waiting_segments,
            "lost_segments": meeting.session.lost_segments,
            "transcription_failing": meeting.session.transcription_failing,
            "closed": meeting.closed,
            "finalization": meeting.finalization,
            "unsaved_meetings": [
                {"meeting_id": unsaved_id, "title": unsaved.session.metadata.title}
                for unsaved_id, unsaved in list(self._unsaved.items())
            ],
            "controls": controls,
        }

    def notice_acknowledgement(self) -> dict[str, Any] | None:
        """This host device's acknowledgement of the current notice, if any."""
        return current_notice_acknowledgement(self._device_id())

    def meeting_title(self, meeting_id: str) -> str | None:
        """The current title of ``meeting_id`` while this controller still holds it."""
        meeting = self._meeting
        if meeting is None or meeting.session.session_id != meeting_id:
            meeting = self._unsaved.get(meeting_id)
        return (meeting.session.metadata.title or None) if meeting is not None else None

    def is_active(self) -> bool:
        """Whether a meeting may still capture or process audio, which rules out a new start."""
        with self._lock:
            return self._meeting is not None and not self._meeting.closed

    # -- control ---------------------------------------------------------------------------

    def start(
        self,
        *,
        explicit_user_start: bool,
        notice_language: NoticeLanguage | None,
        acknowledged_notice_sha256: str | None,
        title: str,
        agenda: str,
        vault_root: Path,
        vault_binding_id: str,
        trace_id: str = "",
        device_input: DeviceAudioInput | None = None,
        source: str = "desktop",
    ) -> dict[str, Any]:
        """Start a meeting behind the S2 gate. ``CaptureStartRefused`` propagates unchanged.

        Without a hash in the command, the device's recorded acknowledgement of the current notice
        is used; a hash in the command that matches the current notice is recorded for the device
        before the microphone opens.
        """
        with self._lock:
            if self.is_active():
                raise MeetingCaptureControlError(
                    "meeting_already_active", "Stop the current meeting before starting another."
                )
            session_id = str(uuid.uuid4())
            device_id = device_input.device_id if device_input is not None else self._device_id()
            if acknowledged_notice_sha256:
                # Record the acknowledgement before anything opens, so a ledger failure leaves no
                # microphone running. A stale or altered hash is not recorded; the gate refuses it.
                if explicit_user_start is True and notice_language is not None:
                    try:
                        record_notice_acknowledgement(
                            device_id=device_id,
                            notice_language=notice_language,
                            notice_sha256=acknowledged_notice_sha256,
                        )
                    except NoticeAcknowledgementMismatch:
                        pass
            else:
                recorded = current_notice_acknowledgement(device_id)
                if recorded is not None:
                    notice_language = recorded["notice_language"]
                    acknowledged_notice_sha256 = recorded["notice_sha256"]
            language: NoticeLanguage = notice_language or "sv"
            session = self._session_factory(
                session_id=session_id,
                device_id=device_id,
                metadata=MeetingMetadata(
                    title=title.strip() or default_meeting_title(), agenda=agenda.strip()
                ),
                trace_id=trace_id,
            )
            audio_input: AudioInput = (
                device_input if device_input is not None else self._input_factory()
            )
            sink = QueuedSessionSink(session)
            capture = DesktopAudioCapture(audio_input, sink=sink, vault_root=vault_root)
            capture.subscribe(sink.on_capture_state)
            try:
                capture.start(
                    CaptureStartRequest(
                        session_id=session_id,
                        device_id=device_id,
                        explicit_user_start=explicit_user_start,
                        notice_language=language,
                        acknowledged_notice_sha256=acknowledged_notice_sha256,
                    ),
                    trace_id=trace_id,
                )
            except BaseException:
                sink.drain(timeout=5.0)
                raise
            meeting = _Meeting(
                session=session,
                capture=capture,
                sink=sink,
                vault_root=vault_root,
                vault_binding_id=vault_binding_id,
                device_id=device_id,
                source=source,
                audio_input=audio_input,
            )
            previous = self._meeting
            if previous is not None and previous.finalization is None:
                self._unsaved[previous.session.session_id] = previous
            self._meeting = meeting
            self._start_pump(meeting)
            return self.status()

    def push_audio(
        self, *, device_id: str, session_id: str, seq: int, pcm: bytes
    ) -> dict[str, Any]:
        """Capture one device segment in this request. Never waits on the controller lock, so a
        device keeps getting answers while a stop drains ASR."""
        meeting = self.device_meeting(device_id=device_id, session_id=session_id)
        audio_input = meeting.audio_input
        if not isinstance(audio_input, DeviceAudioInput):
            raise MeetingCaptureControlError(
                "meeting_not_device_driven", "This meeting does not take device audio."
            )
        try:
            outcome = audio_input.deliver(
                seq, pcm, lambda: meeting.capture.pump(max_chunks=1), on_gap=meeting.sink.gap
            )
        except DeviceSegmentRejected as exc:
            raise MeetingCaptureControlError(exc.code, str(exc)) from exc
        return {"seq": seq, "outcome": outcome, "gaps": list(audio_input.gaps)}

    def device_meeting(self, *, device_id: str, session_id: str) -> _Meeting:
        """The current meeting when it belongs to this device and session."""
        meeting = self._meeting
        if (
            meeting is None
            or meeting.session.session_id != session_id
            or meeting.device_id != device_id
        ):
            raise MeetingCaptureControlError(
                "meeting_not_active", "This device has no such meeting running."
            )
        return meeting

    def device_command(
        self, *, device_id: str, session_id: str, command: str, last_seq: int | None = None
    ) -> dict[str, Any]:
        """Pause, resume or stop the device's own meeting; checked and run under one lock.

        On stop, ``last_seq`` is the device's last segment number: segments after the last one
        taken are recorded as missing before the session closes, never read as complete.
        """
        if command not in ("pause", "resume", "stop"):
            raise ValueError(command)
        with self._lock:
            meeting = self.device_meeting(device_id=device_id, session_id=session_id)
            audio_input = meeting.audio_input
            if (
                command == "stop"
                and last_seq
                and isinstance(audio_input, DeviceAudioInput)
                and not meeting.closed
                and meeting.capture.status().state
                in (CaptureState.RECORDING, CaptureState.PAUSED, CaptureState.FAILED)
            ):  # the session worker still runs, so the missing slots are spent before close
                try:
                    audio_input.close_out(last_seq, meeting.sink.trailing_gap)
                except DeviceSegmentRejected as exc:
                    raise MeetingCaptureControlError(exc.code, str(exc)) from exc
            result: dict[str, Any] = getattr(self, command)()
            return result

    def update_metadata(self, *, title: str, agenda: str) -> dict[str, Any]:
        """Edit the current meeting's title and agenda, during or after the meeting.

        The next card refresh uses the new agenda; a cleared title falls back to a dated default.
        """
        with self._lock:
            meeting = self._meeting
            if meeting is None:
                raise MeetingCaptureControlError(
                    "meeting_not_active", "There is no meeting to edit."
                )
            meeting.session.metadata = MeetingMetadata(
                title=title.strip() or default_meeting_title(), agenda=agenda.strip()
            )
            return self.status()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            meeting = self._require_open("pause")
            self._control(meeting.capture.pause)
            return self.status()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            meeting = self._require_open("resume")
            self._control(meeting.capture.resume)
            self._start_pump(meeting)
            return self.status()

    def stop(self) -> dict[str, Any]:
        """Stop the microphone, process what was captured and close the ledger session.

        Needs no write authority and writes nothing to the vault; ``finalize`` writes the
        transcript. A repeated stop of a closed meeting returns its status unchanged.
        """
        with self._lock:
            meeting = self._meeting
            if meeting is None or meeting.finalization is not None:
                raise MeetingCaptureControlError(
                    "meeting_not_active", "There is no meeting to stop."
                )
            if meeting.closed:
                return self.status()
            state = meeting.capture.status().state
            if state in (CaptureState.RECORDING, CaptureState.PAUSED, CaptureState.FAILED):
                self._control(meeting.capture.stop)
            if meeting.capture.status().state is not CaptureState.STOPPED:
                # The device did not close: never report a stopped meeting while it may record.
                raise MeetingCaptureControlError(
                    "capture_stop_failed",
                    meeting.capture.status().error or "capture did not stop",
                )
            pump = meeting.pump
            if pump is not None:
                pump.join(timeout=5.0)
            if not meeting.sink.drain():
                raise MeetingCaptureControlError(
                    "meeting_still_processing", "Captured audio is still being transcribed."
                )
            meeting.session.close()
            meeting.closed = True
            return self.status()

    def finalize(
        self,
        *,
        vault_binding_id: str | None,
        authorize: Authorize | None,
        meeting_id: str | None = None,
    ) -> dict[str, Any]:
        """Write a closed meeting's transcript inside the host's governed window.

        ``meeting_id`` names the current meeting or one set aside unsaved; the default is the
        current one. Only an ``authorize`` for the meeting's own vault binding is accepted;
        anything else writes nothing and leaves ``finalize`` available.
        """
        with self._lock:
            meeting = self._meeting
            if meeting_id is not None and (
                meeting is None or meeting.session.session_id != meeting_id
            ):
                meeting = self._unsaved.get(meeting_id)
            if meeting is None or meeting.finalization is not None or not meeting.closed:
                raise MeetingCaptureControlError(
                    "meeting_not_closed", "Stop the meeting before saving its transcript."
                )
            if authorize is None or vault_binding_id != meeting.vault_binding_id:
                raise MeetingCaptureControlError(
                    "finalization_authority_required",
                    "Select the meeting's vault to save its transcript.",
                )
            meeting.finalization = meeting.session.finalize(
                vault_root=meeting.vault_root,
                vault_binding_id=meeting.vault_binding_id,
                authorize=authorize,
            )
            self._unsaved.pop(meeting.session.session_id, None)
            return self.status()

    # -- internals -------------------------------------------------------------------------

    def _require_open(self, command: str) -> _Meeting:
        meeting = self._meeting
        if meeting is None or meeting.closed:
            raise MeetingCaptureControlError(
                "meeting_not_active", f"There is no meeting to {command}."
            )
        return meeting

    @staticmethod
    def _control(command: Callable[[], Any]) -> None:
        from app.heimdal.desktop_audio_capture import CaptureControlError

        try:
            command()
        except CaptureControlError as exc:
            raise MeetingCaptureControlError("capture_control_refused", str(exc)) from exc

    def _start_pump(self, meeting: _Meeting) -> None:
        if not self._run_pump or isinstance(meeting.audio_input, DeviceAudioInput):
            return  # a device meeting is pumped by each posted segment
        with meeting.pump_lock:
            if meeting.pump is not None:
                return  # the live reader keeps reading after a resume
            meeting.pump = threading.Thread(
                target=self._read_while_recording,
                args=(meeting,),
                name=f"meeting-capture-{meeting.session.session_id}",
                daemon=True,
            )
            meeting.pump.start()

    @staticmethod
    def _read_while_recording(meeting: _Meeting) -> None:
        """Read the device for as long as the meeting records, across pause/resume cycles.

        A read that was in flight across a pause and resume returns nothing (its generation is
        stale); the loop then reads again rather than leaving a recording meeting unread.
        """
        while True:
            with meeting.pump_lock:
                if meeting.capture.status().state is not CaptureState.RECORDING:
                    meeting.pump = None
                    return
            meeting.capture.pump(max_chunks=1)

    def pump(self, max_chunks: int) -> int:
        """Deliver captured chunks inline (hosts without a pump thread, and tests)."""
        with self._lock:
            meeting = self._meeting
        if meeting is None or isinstance(meeting.audio_input, DeviceAudioInput):
            return 0  # a device meeting is pumped only by its posted segments
        return meeting.capture.pump(max_chunks=max_chunks)

    def wait_idle(self) -> None:
        """Wait until everything captured so far has been processed (inline hosts and tests)."""
        meeting = self._meeting
        if meeting is not None:
            meeting.sink.wait_idle()


MEETING_CAPTURE = MeetingCaptureController()

__all__ = [
    "DESKTOP_AUDIO_DEVICE_ENV",
    "DESKTOP_DEVICE_ID_ENV",
    "MEETING_CAPTURE",
    "MeetingCaptureControlError",
    "MeetingCaptureStartRequest",
    "MeetingCaptureController",
    "MeetingFinalizeRequest",
    "MeetingMetadataUpdate",
    "default_meeting_title",
    "QueuedSessionSink",
    "desktop_device_id",
    "notice_payload",
]
