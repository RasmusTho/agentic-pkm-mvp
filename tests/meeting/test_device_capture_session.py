"""A registered capture device drives a live-assisted meeting on the hub (#6773).

The device routes run through the real app: the S2 gate, the session runner with its ledger,
cards and governed finalization. Only local ASR and retrieval are stand-ins.
"""

from __future__ import annotations

import functools
import io
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.governance.meeting_capture_gate import notice_sha256
from app.heimdal import consent_ledger
from app.meeting_context import capture_controller
from app.meeting_context.capture_controller import MeetingCaptureController
from app.meeting_context.desktop_session import DesktopMeetingSession
from app.meeting_context.notice_acknowledgement import record_notice_acknowledgement
from app.meeting_context.sidecar_cards import SIDECAR_BOARD
from app.receipts import meeting_consent_receipts
from app.write_guard import WriteGuard
from tests.meeting.test_desktop_session import (  # noqa: F401 - pytest fixtures
    SEGMENT_SECONDS,
    _speech,
    runtime,
    transcript_authority,
)
from tests.meeting.test_meeting_journey import SCRIPT

pytestmark = pytest.mark.not_pg

MAC = "owner-mac"
LOOPBACK = ("127.0.0.1", 50000)


def _wav(pcm: bytes, *, rate: int = 16000, channels: int = 1) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    return buffer.getvalue()


@pytest.fixture
def hub(transcript_authority, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    root, binding_id, _authorize = transcript_authority
    consent_ledger.reset_memory_consent_ledger()
    monkeypatch.setattr(
        meeting_consent_receipts,
        "DEFAULT_WRITE_GUARD",
        WriteGuard(snapshot_fn=lambda: {"state": "healthy"}),
    )
    controller = MeetingCaptureController(
        session_factory=functools.partial(DesktopMeetingSession, segment_seconds=SEGMENT_SECONDS),
    )
    monkeypatch.setattr(capture_controller, "MEETING_CAPTURE", controller)
    yield root, controller, TestClient(app, client=LOOPBACK)
    consent_ledger.reset_memory_consent_ledger()


def _acknowledge() -> None:
    record_notice_acknowledgement(
        device_id=MAC, notice_language="sv", notice_sha256=notice_sha256("sv")
    )


def _start(client: TestClient, **body) -> dict:
    response = client.post(
        "/api/heimdal/meeting/device/start", json={"device_id": MAC, "source": "teams", **body}
    )
    assert response.status_code == 200, response.text
    return response.json()["capture"]


def _post(client: TestClient, meeting_id: str, seq: int, data: bytes, device: str = MAC):
    return client.post(
        f"/api/heimdal/meeting/device/{meeting_id}/audio",
        params={"device_id": device, "seq": seq},
        content=data,
        headers={"Content-Type": "audio/wav"},
    )


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


def test_device_journey_from_segments_to_transcript(hub) -> None:
    root, controller, client = hub
    _acknowledge()
    started = _start(client, title="Orion weekly")
    meeting_id = started["meeting_id"]
    assert started["state"] == "recording" and started["source"] == "teams"
    assert started["device_id"] == MAC and started["input_source"] == f"Device {MAC}"

    for seq, line in enumerate(SCRIPT, start=1):
        posted = _post(client, meeting_id, seq, _wav(_speech(line)))
        assert posted.status_code == 200, posted.text
        assert posted.json()["outcome"] == "accepted"
    controller.wait_idle()
    assert SIDECAR_BOARD.cards_for(meeting_id), "the device's audio produced no cards"
    assert controller.status()["admitted_segments"] == len(SCRIPT)

    # Pause refuses audio (the device keeps it); resume takes it again.
    control = {"device_id": MAC}
    paused = client.post(f"/api/heimdal/meeting/device/{meeting_id}/pause", json=control)
    assert paused.json()["capture"]["state"] == "paused"
    refused = _post(client, meeting_id, len(SCRIPT) + 1, _wav(_speech("While paused.")))
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "capture_not_recording"
    client.post(f"/api/heimdal/meeting/device/{meeting_id}/resume", json=control)
    assert (
        _post(client, meeting_id, len(SCRIPT) + 1, _wav(_speech("Back again."))).json()["outcome"]
        == "accepted"
    )

    # Another device cannot control this meeting.
    foreign = client.post(
        f"/api/heimdal/meeting/device/{meeting_id}/stop", json={"device_id": "other-mac"}
    )
    assert foreign.status_code == 409

    before = _files(root)
    stopped = client.post(
        f"/api/heimdal/meeting/device/{meeting_id}/stop",
        json={**control, "last_seq": len(SCRIPT) + 1},
    )
    assert stopped.status_code == 200, stopped.text
    capture = stopped.json()["capture"]
    receipt = capture["finalization"]["receipt"]
    assert receipt["completeness"] == "complete"
    assert _files(root) - before == {receipt["artifact_refs"]["transcript"]}
    assert capture["controls"] == ["start"]


def test_start_refused_without_device_acknowledgement(hub) -> None:
    root, controller, client = hub
    before = _files(root)
    response = client.post("/api/heimdal/meeting/device/start", json={"device_id": MAC})
    assert response.status_code == 403
    assert "notice_not_acknowledged" in response.json()["detail"]["refusals"]
    assert controller.status()["active"] is False
    assert _files(root) == before

    # Acknowledging in the start command itself works once and is then remembered.
    started = _start(client, notice_language="sv", acknowledged_notice_sha256=notice_sha256("sv"))
    assert started["state"] == "recording"


def test_duplicate_and_missing_segments(hub) -> None:
    _root, controller, client = hub
    _acknowledge()
    meeting_id = _start(client)["meeting_id"]
    first = _wav(_speech(SCRIPT[0]))
    assert _post(client, meeting_id, 1, first).json()["outcome"] == "accepted"
    assert _post(client, meeting_id, 1, first).json()["outcome"] == "duplicate"
    skipped = _post(client, meeting_id, 4, _wav(_speech(SCRIPT[1]))).json()
    assert skipped["outcome"] == "accepted" and skipped["gaps"] == [2, 3]
    controller.wait_idle()
    assert controller.status()["admitted_segments"] == 2  # the duplicate was not captured twice
    assert controller.status()["device_gaps"] == [2, 3]

    # A skipped number posted later is refused, never acknowledged as a duplicate (review P1).
    late = _post(client, meeting_id, 2, _wav(_speech(SCRIPT[2])))
    assert late.status_code == 422
    assert late.json()["detail"]["error"] == "segment_gap_closed"
    # A runaway number is refused instead of recording a huge gap.
    runaway = _post(client, meeting_id, 10**9, first)
    assert runaway.json()["detail"]["error"] == "segment_seq_jump"
    assert controller.status()["device_gaps"] == [2, 3]

    # Malformed audio is refused with a typed error and captures nothing.
    assert _post(client, meeting_id, 5, b"not a wav").json()["detail"]["error"] == "segment_not_wav"
    stereo = _post(client, meeting_id, 5, _wav(b"\0\0\0\0" * 100, channels=2))
    assert stereo.status_code == 422
    assert stereo.json()["detail"]["error"] == "segment_format_unsupported"
    too_long = _post(client, meeting_id, 5, _wav(b"\0\0" * 16000 * 21))
    assert too_long.json()["detail"]["error"] == "segment_too_long"
    # Audio for another device's meeting is refused.
    assert _post(client, meeting_id, 5, first, device="other-mac").status_code == 409

    # The device's gap reaches finalization: the transcript is never saved as complete (review P1).
    stopped = client.post(f"/api/heimdal/meeting/device/{meeting_id}/stop", json={"device_id": MAC})
    receipt = stopped.json()["capture"]["finalization"]["receipt"]
    assert receipt["completeness"] != "complete"
    assert len(receipt["missing_seqs"]) == 2


def test_device_routes_refuse_public_peers(hub) -> None:
    _root, controller, _client = hub
    _acknowledge()
    public = TestClient(app, client=("203.0.113.7", 50000))
    for method, path, kwargs in (
        ("post", "/api/heimdal/meeting/device/start", {"json": {"device_id": MAC}}),
        ("post", "/api/heimdal/meeting/device/m/audio?device_id=x&seq=1", {"content": b""}),
        ("post", "/api/heimdal/meeting/device/m/stop", {"json": {"device_id": MAC}}),
        ("get", "/api/heimdal/meeting/device/notice?device_id=x", {}),
        (
            "post",
            "/api/heimdal/meeting/device/acknowledge",
            {
                "json": {
                    "device_id": MAC,
                    "notice_language": "sv",
                    "notice_sha256": notice_sha256("sv"),
                }
            },
        ),
    ):
        response = getattr(public, method)(path, **kwargs)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["detail"]["error"] == "public_ingress_refused"
    assert controller.status()["active"] is False


def test_segment_refused_while_paused_is_not_acknowledged_later(hub) -> None:
    """Review P1: a segment refused during a pause, retried after resume, is never acknowledged."""
    _root, controller, client = hub
    _acknowledge()
    meeting_id = _start(client)["meeting_id"]
    control = {"device_id": MAC}
    assert _post(client, meeting_id, 1, _wav(_speech(SCRIPT[0]))).json()["outcome"] == "accepted"
    client.post(f"/api/heimdal/meeting/device/{meeting_id}/pause", json=control)
    assert _post(client, meeting_id, 2, _wav(_speech(SCRIPT[1]))).status_code == 409
    client.post(f"/api/heimdal/meeting/device/{meeting_id}/resume", json=control)
    assert _post(client, meeting_id, 3, _wav(_speech(SCRIPT[2]))).json()["outcome"] == "accepted"
    retried = _post(client, meeting_id, 2, _wav(_speech(SCRIPT[1])))
    assert retried.status_code == 422 and retried.json()["detail"]["error"] == "segment_gap_closed"
    controller.wait_idle()
    assert controller.status()["admitted_segments"] == 2


def test_stop_without_authority_writes_nothing(hub, monkeypatch: pytest.MonkeyPatch) -> None:
    root, controller, client = hub
    _acknowledge()
    meeting_id = _start(client)["meeting_id"]
    assert _post(client, meeting_id, 1, _wav(_speech(SCRIPT[0]))).status_code == 200
    from app.api import meeting_capture_authority

    def no_authority(*_args, **_kwargs):
        raise LookupError("no governed write context")

    monkeypatch.setattr(meeting_capture_authority, "governed_authorize", no_authority)
    before = _files(root)
    stopped = client.post(f"/api/heimdal/meeting/device/{meeting_id}/stop", json={"device_id": MAC})
    assert stopped.status_code == 200, stopped.text
    capture = stopped.json()["capture"]
    assert capture["closed"] is True and capture["controls"] == ["finalize", "start"]
    assert _files(root) == before


def test_withdrawn_gap_spends_no_slot() -> None:
    """A gap announced for a segment the capture then refused is withdrawn, not counted."""
    from app.meeting_context.device_audio import DeviceAudioInput, DeviceSegmentRejected

    calls: list[int] = []
    audio_input = DeviceAudioInput(MAC)
    audio_input.open()
    with pytest.raises(DeviceSegmentRejected):
        audio_input.deliver(3, b"\0\0", lambda: 0, on_gap=calls.append)
    assert calls == [2, 0]
    assert audio_input.gaps == []
    assert audio_input.deliver(3, b"\0\0", lambda: 1, on_gap=calls.append) == "accepted"
    assert calls == [2, 0, 2]
    assert audio_input.gaps == [1, 2]


def test_a_failed_gap_flush_still_captures_the_accepted_segment() -> None:
    """Review P1: when flushing before a gap fails, the acknowledged segment is still processed."""
    from app.meeting_context.capture_controller import QueuedSessionSink

    class FakeSession:
        session_id = "m-gap"

        def __init__(self) -> None:
            self.chunks: list[object] = []

        def mark_gap(self, slots: int) -> None:
            raise RuntimeError("admission failed")

        def __call__(self, chunk: object) -> None:
            self.chunks.append(chunk)

        def on_capture_state(self, change: object) -> None:
            pass

    session = FakeSession()
    sink = QueuedSessionSink(session)  # type: ignore[arg-type]
    sink.gap(2)
    sink("chunk-after-gap")  # type: ignore[arg-type]
    assert sink.drain()
    assert session.chunks == ["chunk-after-gap"]
    assert sink.last_error is not None and "admission failed" in sink.last_error


def test_audio_lost_just_before_stop_is_reported_missing(hub) -> None:
    """Review: segments the device numbered but the hub never took before stop are missing."""
    _root, controller, client = hub
    _acknowledge()
    meeting_id = _start(client)["meeting_id"]
    assert _post(client, meeting_id, 1, _wav(_speech(SCRIPT[0]))).json()["outcome"] == "accepted"
    stopped = client.post(
        f"/api/heimdal/meeting/device/{meeting_id}/stop", json={"device_id": MAC, "last_seq": 3}
    )
    assert stopped.status_code == 200, stopped.text
    receipt = stopped.json()["capture"]["finalization"]["receipt"]
    assert receipt["completeness"] != "complete"
    assert len(receipt["missing_seqs"]) == 2
    assert stopped.json()["capture"]["device_gaps"] == [2, 3]


def test_a_runaway_last_seq_still_stops_the_meeting() -> None:
    from app.meeting_context.device_audio import MAX_SEQ_JUMP, DeviceAudioInput

    spent: list[int] = []
    audio_input = DeviceAudioInput(MAC)
    audio_input.close_out(10**9, spent.append)
    assert spent == [MAX_SEQ_JUMP]
