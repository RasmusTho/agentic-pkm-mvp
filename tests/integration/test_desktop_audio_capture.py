"""Desktop audio capture adapter (MCA-S3, issue #6705).

Fake-device tests drive the real start command (S2 gate, receipt, ledger session); the live
``FfmpegAudioInput`` process path is exercised with a local stand-in process.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from app.governance.meeting_capture_gate import CaptureStartRequest, notice_sha256
from app.heimdal import meeting_ledger
from app.heimdal.desktop_audio_capture import (
    AudioInputError,
    CaptureControlError,
    CapturedAudio,
    CaptureState,
    CaptureStateChange,
    DesktopAudioCapture,
    FfmpegAudioInput,
)
from app.heimdal.desktop_capture_start import CaptureStartRefused
from app.receipts import meeting_consent_receipts
from app.receipts.meeting_consent_receipts import get_meeting_consent_receipt

DEVICE = "desk-1"
CHUNK = b"\x01\x00" * 16_000  # one second of 16 kHz mono s16le


class FakeAudioInput:
    """A local device stand-in that records every open/read/close."""

    def __init__(self, *, fail_open: bool = False, chunks: int = 100, fail_read_at: int | None = None) -> None:
        self.source_name = "Built-in Microphone"
        self.fail_open = fail_open
        self.remaining = chunks
        self.fail_read_at = fail_read_at
        self.is_open = False
        self.opens = 0
        self.reads = 0

    def open(self) -> None:
        self.opens += 1
        if self.fail_open:
            raise AudioInputError("device busy")
        self.is_open = True

    def read(self) -> bytes:
        assert self.is_open, "read from a closed input"
        self.reads += 1
        if self.fail_read_at is not None and self.reads >= self.fail_read_at:
            raise OSError("device unplugged")
        if self.remaining <= 0:
            return b""
        self.remaining -= 1
        return CHUNK

    def close(self) -> None:
        self.is_open = False


@pytest.fixture(autouse=True)
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("HEIMDAL_MEETING_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setattr(
        meeting_consent_receipts.DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "ok"}
    )
    vault = tmp_path / "vault"
    vault.mkdir()
    return vault


def _request(**overrides) -> CaptureStartRequest:
    values = {
        "session_id": str(uuid4()),
        "device_id": DEVICE,
        "explicit_user_start": True,
        "notice_language": "en",
        "acknowledged_notice_sha256": notice_sha256("en"),
    }
    values.update(overrides)
    return CaptureStartRequest(**values)


def _capture(device: FakeAudioInput, vault: Path, chunks: list[CapturedAudio] | None = None):
    changes: list[CaptureStateChange] = []
    capture = DesktopAudioCapture(
        device, sink=(chunks.append if chunks is not None else None), vault_root=vault
    )
    capture.subscribe(changes.append)
    return capture, changes


def test_no_capture_without_explicit_start(runtime: Path) -> None:
    device = FakeAudioInput()
    chunks: list[CapturedAudio] = []
    capture, changes = _capture(device, runtime, chunks)

    # Constructing and pumping an idle session reads nothing.
    assert capture.pump(max_chunks=5) == 0
    assert device.opens == 0 and capture.status().state is CaptureState.IDLE

    # A start without the explicit user start (or without the notice) is refused by the S2 gate.
    for request in (
        _request(explicit_user_start=False),
        _request(acknowledged_notice_sha256=None),
    ):
        with pytest.raises(CaptureStartRefused):
            capture.start(request)
        assert meeting_ledger.get_meeting_session(request.session_id) is None
        assert get_meeting_consent_receipt(request.session_id, runtime) is None
    assert device.opens == 0 and device.reads == 0 and chunks == [] and changes == []
    assert capture.status().recording is False

    # The explicit, acknowledged start opens the input and the desktop ledger session.
    request = _request()
    status = capture.start(request)
    assert status.recording is True and device.opens == 1
    session = meeting_ledger.get_meeting_session(request.session_id)
    assert session is not None and session.ingress_source == meeting_ledger.SOURCE_DESKTOP
    assert get_meeting_consent_receipt(request.session_id, runtime) is not None
    assert capture.pump(max_chunks=2) == 2
    assert [chunk.offset_s for chunk in chunks] == [0.0, 1.0]
    assert all(chunk.session_id == request.session_id for chunk in chunks)

    with pytest.raises(CaptureControlError):
        capture.start(_request())


def test_pause_stop_transitions(runtime: Path) -> None:
    device = FakeAudioInput()
    chunks: list[CapturedAudio] = []
    capture, changes = _capture(device, runtime, chunks)
    capture.start(_request())
    capture.pump()

    paused = capture.pause()
    assert paused.state is CaptureState.PAUSED and paused.recording is False
    assert device.is_open is False  # pause ends capture, not just the display
    reads = device.reads
    assert capture.pump(max_chunks=3) == 0 and device.reads == reads

    resumed = capture.resume()
    assert resumed.recording is True and device.is_open is True and device.opens == 2
    capture.pump()
    # Captured-audio offsets do not advance during a pause.
    assert [chunk.offset_s for chunk in chunks] == [0.0, 1.0]

    stopped = capture.stop()
    assert stopped.state is CaptureState.STOPPED and stopped.recording is False
    assert device.is_open is False
    assert capture.pump(max_chunks=3) == 0
    for command in (capture.pause, capture.resume, capture.stop):
        with pytest.raises(CaptureControlError):
            command()

    assert [(c.previous, c.current, c.reason) for c in changes] == [
        (CaptureState.IDLE, CaptureState.RECORDING, "start"),
        (CaptureState.RECORDING, CaptureState.PAUSED, "pause"),
        (CaptureState.PAUSED, CaptureState.RECORDING, "resume"),
        (CaptureState.RECORDING, CaptureState.STOPPED, "stop"),
    ]

    # Stop from paused also ends capture with its own state change.
    device2 = FakeAudioInput()
    capture2, changes2 = _capture(device2, runtime)
    capture2.start(_request())
    capture2.pause()
    capture2.stop()
    assert changes2[-1].previous is CaptureState.PAUSED and changes2[-1].current is CaptureState.STOPPED


def test_active_state_exposed(runtime: Path) -> None:
    device = FakeAudioInput()
    capture, changes = _capture(device, runtime)
    idle = capture.status().as_surface()
    assert idle["state"] == "idle" and idle["recording"] is False
    assert idle["input_source"] == "Built-in Microphone" and idle["controls"] == ["start"]

    request = _request()
    view = capture.start(request).as_surface()
    assert view["session_id"] == request.session_id
    assert view["state"] == "recording" and view["recording"] is True
    assert view["input_source"] == "Built-in Microphone"
    assert view["controls"] == ["pause", "stop"]
    assert changes[-1].input_source == "Built-in Microphone"

    assert capture.pause().as_surface()["controls"] == ["resume", "stop"]
    assert capture.stop().as_surface()["controls"] == []

    # A raising surface listener never changes capture state.
    def broken(_: CaptureStateChange) -> None:
        raise RuntimeError("surface gone")

    device2 = FakeAudioInput()
    capture2 = DesktopAudioCapture(device2, vault_root=runtime)
    capture2.subscribe(broken)
    assert capture2.start(_request()).recording is True


def test_capture_failure_reports_not_recording(runtime: Path) -> None:
    # The device cannot open: the session exists but the surface shows failed, never active.
    device = FakeAudioInput(fail_open=True)
    capture, changes = _capture(device, runtime)
    status = capture.start(_request())
    assert status.state is CaptureState.FAILED and status.recording is False
    assert status.error == "AudioInputError: device busy" and status.controls == ("stop",)
    assert changes[-1].current is CaptureState.FAILED and changes[-1].reason == "start_failed"
    assert capture.stop().state is CaptureState.STOPPED

    # The device fails mid-capture.
    device = FakeAudioInput(fail_read_at=2)
    capture, changes = _capture(device, runtime)
    capture.start(_request())
    assert capture.pump(max_chunks=5) == 1
    status = capture.status()
    assert status.recording is False and status.state is CaptureState.FAILED
    assert status.error == "OSError: device unplugged" and device.is_open is False
    assert changes[-1].reason == "input_failed"

    # The input ends (empty read) and resume cannot reopen it.
    device = FakeAudioInput(chunks=1)
    capture, _ = _capture(device, runtime)
    capture.start(_request())
    capture.run()
    assert capture.status().state is CaptureState.FAILED
    assert capture.status().error == "AudioInputError: audio input ended"

    device = FakeAudioInput()
    capture, _ = _capture(device, runtime)
    capture.start(_request())
    capture.pause()
    device.fail_open = True
    assert capture.resume().recording is False

    # Audio the sink cannot take is not captured.
    def refusing_sink(_: CapturedAudio) -> None:
        raise RuntimeError("admission refused")

    device = FakeAudioInput()
    capture = DesktopAudioCapture(device, sink=refusing_sink, vault_root=runtime)
    capture.start(_request())
    assert capture.pump() == 0
    assert capture.status().recording is False and device.is_open is False
    assert capture.status().error == "RuntimeError: admission refused"

    # A close that fails on pause reports failed, never paused while the device may run.
    class StuckInput(FakeAudioInput):
        stuck = True

        def close(self) -> None:
            if self.stuck:
                raise OSError("cannot release device")
            super().close()

    device = StuckInput()
    capture, _ = _capture(device, runtime)
    capture.start(_request())
    status = capture.pause()
    assert status.state is CaptureState.FAILED and status.recording is False
    # Stop cannot report stopped while the input is still open: it stays failed with stop offered.
    status = capture.stop()
    assert status.state is CaptureState.FAILED and status.controls == ("stop",)
    assert status.error == "OSError: cannot release device"
    device.stuck = False
    assert capture.stop().state is CaptureState.STOPPED


def _stand_in(script: str) -> list[str]:
    return [sys.executable, "-c", script]


def test_ffmpeg_input_reads_local_process_pcm() -> None:
    live = FfmpegAudioInput(
        argv=_stand_in(
            "import sys,time\n"
            "sys.stdout.buffer.write(b'\\x00\\x01'*16000); sys.stdout.buffer.flush(); time.sleep(30)"
        ),
        source_name="avfoundation:default",
        chunk_seconds=0.5,
        startup_grace_s=0.3,
    )
    assert live.source_name == "avfoundation:default"
    live.open()
    try:
        assert len(live.read()) == 16_000  # 0.5 s of 16 kHz mono s16le
        assert len(live.read()) == 16_000
    finally:
        live.close()
    with pytest.raises(AudioInputError):
        live.read()


def test_ffmpeg_input_failures_are_input_errors(runtime: Path) -> None:
    missing = FfmpegAudioInput(ffmpeg=str(runtime / "no-such-ffmpeg"), device="0")
    with pytest.raises(AudioInputError):
        missing.open()

    exits = FfmpegAudioInput(argv=_stand_in("import sys; sys.stderr.write('permission denied'); sys.exit(1)"))
    with pytest.raises(AudioInputError, match="permission denied"):
        exits.open()

    capture = DesktopAudioCapture(exits, vault_root=runtime)
    status = capture.start(_request())
    assert status.recording is False and "permission denied" in (status.error or "")


def test_ffmpeg_stderr_is_drained() -> None:
    """KD-3AC6E8E1E061: a chatty ffmpeg must not fill its stderr pipe and stall the audio."""
    live = FfmpegAudioInput(
        argv=_stand_in(
            "import sys,time\n"
            # Far more than a pipe buffer (64 KiB) of warnings before any audio arrives.
            "[sys.stderr.write('warning: dropped frame %d\\n' % i) for i in range(20000)]\n"
            "sys.stderr.flush()\n"
            "sys.stdout.buffer.write(b'\\x00\\x01'*16000); sys.stdout.buffer.flush(); time.sleep(30)"
        ),
        chunk_seconds=0.5,
        startup_grace_s=0.3,
    )
    live.open()
    try:
        read: list[bytes] = []
        reader = threading.Thread(target=lambda: read.append(live.read()), daemon=True)
        reader.start()
        reader.join(timeout=10)
        assert read and len(read[0]) == 16_000, "audio stalled behind a full stderr pipe"
        deadline = time.monotonic() + 5
        while "dropped frame 19999" not in live.stderr_tail and time.monotonic() < deadline:
            time.sleep(0.05)  # the drain thread may still be catching up
        assert "dropped frame 19999" in live.stderr_tail
        assert live.stderr_tail.count("\n") <= 20  # only a bounded tail is kept
    finally:
        live.close()
