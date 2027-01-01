"""Start, pause, resume and stop a desktop meeting from the Companion shell (#6770).

The routes run against the real capture adapter, session runner, ledger and governed finalization;
only the microphone (a fixture device), local ASR and retrieval are stand-ins.
"""

from __future__ import annotations

import functools
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.api.routes import canvas as canvas_routes
from app.api.app import app
from app.api.routes import companion as companion_routes
from app.api.routes import meeting_capture as meeting_capture_routes
from app.governance.meeting_capture_gate import notice_sha256
from app.heimdal import consent_ledger
from app.meeting_context import capture_controller
from app.meeting_context.capture_controller import (
    MeetingCaptureController,
    MeetingCaptureStartRequest,
    MeetingFinalizeRequest,
)
from app.meeting_context.desktop_session import DesktopMeetingSession
from app.meeting_context.sidecar_cards import SIDECAR_BOARD
from app.receipts import meeting_consent_receipts
from app.write_guard import WriteGuard
from companion_ui.workspace.meeting_capture_controls_view import (
    MEETING_CAPTURE_CONTROL_PATH_PATTERN,
    meeting_capture_controls_markup,
    meeting_capture_controls_script,
)
from tests.meeting.test_desktop_session import (  # noqa: F401 - pytest fixtures
    DEVICE,
    SEGMENT_SECONDS,
    _speech,
    runtime,
    transcript_authority,
)
from tests.meeting.test_meeting_journey import SCRIPT, FixtureAudioInput

pytestmark = pytest.mark.not_pg

CHAT_SESSION = "canvas-capture"


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/companion/meeting-capture/stop",
            "headers": [],
            "client": ("127.0.0.1", 50000),
            "query_string": b"",
        }
    )


@pytest.fixture
def host(transcript_authority, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    root, binding_id, _authorize = transcript_authority
    consent_ledger.reset_memory_consent_ledger()  # no notice acknowledgement carries over
    monkeypatch.setenv(capture_controller.DESKTOP_DEVICE_ID_ENV, DEVICE)
    monkeypatch.setattr(
        meeting_consent_receipts,
        "DEFAULT_WRITE_GUARD",
        WriteGuard(snapshot_fn=lambda: {"state": "healthy"}),
    )
    monkeypatch.setattr(
        companion_routes, "_active_companion_vault_root_or_picker", lambda **_: root
    )
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    monkeypatch.setitem(canvas_routes._sessions, CHAT_SESSION, object())
    device = FixtureAudioInput(SCRIPT)
    controller = MeetingCaptureController(
        input_factory=lambda: device,
        session_factory=functools.partial(DesktopMeetingSession, segment_seconds=SEGMENT_SECONDS),
        run_pump=False,
    )
    monkeypatch.setattr(capture_controller, "MEETING_CAPTURE", controller)
    yield root, binding_id, controller, device
    consent_ledger.reset_memory_consent_ledger()


def _start(**overrides: Any) -> dict[str, Any]:
    body = {
        "explicit_user_start": True,
        "notice_language": "en",
        "acknowledged_notice_sha256": notice_sha256("en"),
        "title": "Orion weekly",
        "agenda": "launch date",
    }
    body.update(overrides)
    return companion_routes.start_companion_meeting_capture(
        MeetingCaptureStartRequest.model_validate(body), _request()
    )["capture"]


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


def test_start_requires_notice(host, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _binding_id, controller, device = host
    shown = meeting_capture_routes.read_meeting_capture()
    assert shown["capture"]["controls"] == ["start"]
    assert shown["notice"]["texts"]["en"]["sha256"] == notice_sha256("en")
    assert "locally" in shown["notice"]["texts"]["en"]["text"]
    before = _files(root)

    for refused in (
        {"acknowledged_notice_sha256": None},
        {"acknowledged_notice_sha256": notice_sha256("sv")},  # a different notice than shown
        {"explicit_user_start": False},
    ):
        with pytest.raises(HTTPException) as caught:
            _start(**refused)
        assert caught.value.status_code == 403
        assert caught.value.detail["error"] == "capture_start_refused"
    assert not device.is_open and controller.status()["active"] is False
    assert _files(root) == before

    # Meetings finalize into the configured meeting vault, so another selection cannot start one.
    monkeypatch.setenv("HEIMDAL_MEETING_VAULT_ROOT", str(root.parent))
    with pytest.raises(HTTPException) as caught:
        _start()
    assert caught.value.detail["error"] == "meeting_vault_mismatch"
    monkeypatch.setenv("HEIMDAL_MEETING_VAULT_ROOT", str(root))

    started = _start()
    assert started["state"] == "recording" and device.is_open
    assert started["title"] == "Orion weekly"
    assert started["controls"] == ["pause", "stop"]
    assert started["input_source"] == "Fixture microphone"
    with pytest.raises(HTTPException) as caught:
        _start()
    assert caught.value.detail["error"] == "meeting_already_active"


def _finalize(meeting_id: str | None = None) -> dict[str, Any]:
    return companion_routes.finalize_companion_meeting_capture(
        _request(), MeetingFinalizeRequest(meeting_id=meeting_id)
    )["capture"]


def test_controls_and_governed_stop(host) -> None:
    root, _binding_id, controller, device = host
    meeting_id = _start()["meeting_id"]
    assert controller.pump(max_chunks=2) == 2

    # The microphone commands go through the real app, carrying a scoped selection carrier
    # as the shell proxy does: no vault-mutation seal can refuse them.
    client = TestClient(app)
    carrier = {"X-Active-Context-Session": "stale-or-foreign-selection"}
    paused = client.post("/api/companion/meeting-capture/pause", headers=carrier)
    assert paused.status_code == 200, paused.text
    assert paused.json()["capture"]["state"] == "paused" and not device.is_open
    assert paused.json()["capture"]["controls"] == ["resume", "stop"]
    resumed = client.post("/api/companion/meeting-capture/resume", headers=carrier).json()
    assert resumed["capture"]["state"] == "recording" and device.is_open
    assert controller.pump(max_chunks=1) == 1
    controller.wait_idle()
    assert SIDECAR_BOARD.cards_for(meeting_id)

    before = _files(root)
    stopped = client.post("/api/companion/meeting-capture/stop", headers=carrier)
    assert stopped.status_code == 200, stopped.text
    capture = stopped.json()["capture"]
    assert capture["state"] == "stopped" and not device.is_open
    assert capture["closed"] is True and capture["controls"] == ["finalize", "start"]
    assert _files(root) == before  # stopping writes nothing

    finalized = _finalize()
    receipt = finalized["finalization"]["receipt"]
    assert receipt["completeness"] == "complete"
    assert _files(root) - before == {receipt["artifact_refs"]["transcript"]}
    assert finalized["active"] is False and finalized["controls"] == ["start"]


def test_stop_without_authority_writes_nothing(host, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _binding_id, controller, device = host
    _start()
    assert controller.pump(max_chunks=1) == 1
    before = _files(root)
    # A meeting cannot be finalized while it records.
    with pytest.raises(HTTPException) as caught:
        _finalize()
    assert caught.value.detail["error"] == "meeting_not_closed"

    stopped = meeting_capture_routes.stop_meeting_capture()["capture"]
    assert stopped["state"] == "stopped" and not device.is_open

    # No vault selected on the shell: nothing is written and finalize stays available.
    picker = companion_routes.VaultSelectionRequiredResponse.model_construct()
    with monkeypatch.context() as unselected:
        unselected.setattr(
            companion_routes, "_active_companion_vault_root_or_picker", lambda **_: picker
        )
        with pytest.raises(HTTPException) as caught:
            _finalize()
    assert caught.value.detail["error"] == "finalization_authority_required"
    # Another vault's authority does not finalize this meeting either.
    with monkeypatch.context() as other:
        other.setattr(
            companion_routes, "_active_companion_vault_root_or_picker", lambda **_: root.parent
        )
        with pytest.raises(HTTPException) as caught:
            _finalize()
    assert caught.value.detail["error"] == "finalization_authority_required"
    assert _files(root) == before
    assert controller.status()["controls"] == ["finalize", "start"]

    # With the meeting's own vault selected, finalize writes the transcript.
    finalized = _finalize()
    assert finalized["finalization"]["receipt"]["completeness"] == "complete"


def _other_vault_selected(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(
        companion_routes, "_active_companion_vault_root_or_picker", lambda **_: root.parent
    )


def _stop_unsaved(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Stop the meeting; saving its transcript is refused."""
    meeting_capture_routes.stop_meeting_capture()
    with monkeypatch.context() as other:
        _other_vault_selected(other, root)
        with pytest.raises(HTTPException):
            _finalize()


def test_unsaved_meeting_does_not_block_the_next_start(
    host, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _binding_id, controller, device = host
    first = _start(title="First")["meeting_id"]
    assert controller.pump(max_chunks=1) == 1
    _stop_unsaved(monkeypatch, root)

    second = _start(title="Second")
    assert second["state"] == "recording" and device.is_open
    assert second["meeting_id"] != first
    assert second["unsaved_meetings"] == [{"meeting_id": first, "title": "First"}]
    assert controller.meeting_title(first) == "First"

    # The first transcript is saved while the second meeting records.
    before = _files(root)
    saved = _finalize(first)
    assert saved["meeting_id"] == second["meeting_id"]
    assert saved["state"] == "recording" and device.is_open
    assert saved["unsaved_meetings"] == [] and saved["finalization"] is None
    assert len(_files(root) - before) == 1
    with pytest.raises(HTTPException) as caught:
        _finalize(first)  # saved once only
    assert caught.value.detail["error"] == "meeting_not_closed"

    assert controller.pump(max_chunks=1) == 1
    meeting_capture_routes.stop_meeting_capture()
    assert _finalize()["finalization"]["receipt"]["completeness"] == "complete"
    assert len(_files(root) - before) == 2


def test_unsaved_meeting_keeps_its_own_authority(host, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _binding_id, controller, _device = host
    first = _start(title="First")["meeting_id"]
    assert controller.pump(max_chunks=1) == 1
    _stop_unsaved(monkeypatch, root)
    _start(title="Second")

    before = _files(root)
    with monkeypatch.context() as other:
        _other_vault_selected(other, root)
        with pytest.raises(HTTPException) as caught:
            _finalize(first)
    assert caught.value.detail["error"] == "finalization_authority_required"
    with pytest.raises(capture_controller.MeetingCaptureControlError):
        controller.finalize(
            vault_binding_id="another-binding",
            authorize=lambda _locator: pytest.fail("asked for a foreign write"),
            meeting_id=first,
        )
    assert _files(root) == before
    assert [item["meeting_id"] for item in controller.status()["unsaved_meetings"]] == [first]


def test_open_meeting_still_blocks_a_start(host, monkeypatch: pytest.MonkeyPatch) -> None:
    _root, _binding_id, controller, device = host
    _start()
    meeting_capture_routes.pause_meeting_capture()
    with pytest.raises(HTTPException) as caught:
        _start()
    assert caught.value.detail["error"] == "meeting_already_active"

    # The microphone is off, but captured audio is still being processed.
    monkeypatch.setattr(capture_controller.QueuedSessionSink, "drain", lambda *_args: False)
    with pytest.raises(HTTPException) as caught:
        meeting_capture_routes.stop_meeting_capture()
    assert caught.value.detail["error"] == "meeting_still_processing" and not device.is_open
    with pytest.raises(HTTPException) as caught:
        _start()
    assert caught.value.detail["error"] == "meeting_already_active"
    assert controller.status()["unsaved_meetings"] == []


def test_shell_card_saves_unsaved_meetings_and_keeps_typed_details() -> None:
    script = meeting_capture_controls_script()
    assert 'data-testid="meeting-capture-unsaved"' in meeting_capture_controls_markup()
    assert "renderUnsaved(capture.unsaved_meetings || []);" in script
    assert "command('finalize', {meeting_id: meeting.meeting_id});" in script
    details = script[script.index("details.addEventListener('submit'") :]
    assert details.index("if (!saved) { return; }") < details.index("shownMeeting = null;")


def test_status_shows_audio_that_is_not_saved_or_transcribed(
    host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.heimdal import media_ingress
    from app.media import transcribe

    _root, _binding_id, controller, device = host

    def health() -> tuple[int, int, bool]:
        controller.wait_idle()
        capture = meeting_capture_routes.read_meeting_capture()["capture"]
        assert capture["state"] == "recording" and device.is_open
        return (
            capture["waiting_segments"],
            capture["lost_segments"],
            capture["transcription_failing"],
        )

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unavailable")

    # The session binds its ASR engine at start, so the switch is in place before that.
    real_asr = transcribe.run_asr
    asr = {"run": real_asr}
    monkeypatch.setattr(transcribe, "run_asr", lambda *a, **k: asr["run"](*a, **k))
    _start()
    with monkeypatch.context() as outage:
        outage.setattr(media_ingress, "admit_media_bytes", unavailable)
        assert controller.pump(max_chunks=1) == 1
        assert health() == (1, 0, False)
    asr["run"] = unavailable
    assert controller.pump(max_chunks=1) == 1
    assert health() == (0, 0, True)
    asr["run"] = real_asr
    assert controller.pump(max_chunks=1) == 1
    assert health() == (0, 0, False)

    script = meeting_capture_controls_script()
    for field in ("waiting_segments", "lost_segments", "transcription_failing"):
        assert f"if (capture.{field})" in script


def test_chat_shows_capture_state(host) -> None:
    _root, _binding_id, _controller, _device = host
    assert canvas_routes.read_meeting_capture(CHAT_SESSION)["capture"]["state"] == "idle"
    meeting_id = _start()["meeting_id"]
    shown = canvas_routes.read_meeting_capture(CHAT_SESSION)
    assert shown["read_only"] is True
    assert shown["capture"]["meeting_id"] == meeting_id
    assert shown["capture"]["state"] == "recording"
    assert shown["capture"]["controls"] == []
    with pytest.raises(HTTPException):
        canvas_routes.read_meeting_capture("no-such-session")


def test_processing_never_holds_the_capture_lock(host, monkeypatch: pytest.MonkeyPatch) -> None:
    """KD-00A90743F170: slow ASR must not delay delivery or pause, or keep the microphone open."""
    _root, _binding_id, controller, device = host
    release = threading.Event()
    real_call = DesktopMeetingSession.__call__

    def blocked_call(self: DesktopMeetingSession, chunk: Any) -> None:
        release.wait()  # no timeout: the session stays busy until the test releases it
        real_call(self, chunk)

    monkeypatch.setattr(DesktopMeetingSession, "__call__", blocked_call)
    _start()
    outcome: dict[str, Any] = {}

    def capture_and_pause() -> None:
        outcome["delivered"] = controller.pump(max_chunks=1)
        outcome["paused"] = meeting_capture_routes.pause_meeting_capture()["capture"]

    worker = threading.Thread(target=capture_and_pause, daemon=True)
    worker.start()
    worker.join(timeout=2)
    try:
        assert not worker.is_alive(), "capture or pause waited for session processing"
        assert not release.is_set()
        assert outcome["delivered"] == 1
        assert outcome["paused"]["state"] == "paused" and not device.is_open
    finally:
        release.set()
    controller.wait_idle()
    assert controller.status()["admitted_segments"] == 1


class _LateDevice:
    """A device whose blocking read returns only after a pause has already closed it."""

    source_name = "Late microphone"

    def __init__(self) -> None:
        self.is_open = False
        self.reads_while_open = 0

    def open(self) -> None:
        self.is_open = True

    def read(self) -> bytes:
        time.sleep(0.15)
        if self.is_open:
            self.reads_while_open += 1
        return _speech("Orion status?")

    def close(self) -> None:
        self.is_open = False


def test_reader_survives_pause_and_resume(host, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read in flight across pause→resume must not leave a recording meeting unread."""
    _root, _binding_id, _controller, _device = host
    device = _LateDevice()
    controller = MeetingCaptureController(
        input_factory=lambda: device,
        session_factory=functools.partial(DesktopMeetingSession, segment_seconds=SEGMENT_SECONDS),
        run_pump=True,
    )
    monkeypatch.setattr(capture_controller, "MEETING_CAPTURE", controller)
    _start()
    time.sleep(0.05)  # the reader is now blocked in its first read
    meeting_capture_routes.pause_meeting_capture()
    meeting_capture_routes.resume_meeting_capture()
    reads_after_resume = device.reads_while_open
    time.sleep(0.8)
    assert controller.status()["state"] == "recording"
    assert device.reads_while_open > reads_after_resume + 2, "nobody reads the open microphone"
    meeting_capture_routes.stop_meeting_capture()
    assert not device.is_open


def test_shell_controls_view() -> None:
    markup = meeting_capture_controls_markup()
    script = meeting_capture_controls_script()
    assert 'data-testid="meeting-capture-notice"' in markup
    assert 'data-testid="meeting-capture-acknowledge"' in markup
    for command in ("start", "pause", "resume", "stop", "finalize", "metadata"):
        assert MEETING_CAPTURE_CONTROL_PATH_PATTERN.fullmatch(
            f"/api/companion/meeting-capture/{command}"
        )
    assert not MEETING_CAPTURE_CONTROL_PATH_PATTERN.fullmatch(
        "/api/companion/meeting-capture/delete"
    )
    assert "innerHTML" not in script
    # A previous meeting's acknowledgement never carries over to the next start.
    assert script.count("resetAcknowledgement();") >= 3
    assert "if (startOffered && form.hidden) { resetAcknowledgement(); }" in script
    start = script.index("form.addEventListener('submit'")
    assert script.index("resetAcknowledgement();", start) < script.index("command('start'", start)


def test_shell_proxies_only_the_capture_commands() -> None:
    from companion_ui.workspace.serve_dev_page import make_handler

    class _Client:
        pass

    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    assert handler_cls.route_allowed("GET", "/api/companion/meeting-capture")
    for command in ("start", "pause", "resume", "stop", "finalize", "metadata"):
        assert handler_cls.route_allowed("POST", f"/api/companion/meeting-capture/{command}")
    assert not handler_cls.route_allowed("POST", "/api/companion/meeting-capture/delete")


def test_shell_one_click_start_after_acknowledgement(host) -> None:
    """#6774: the notice is acknowledged once; later starts are one click with no form."""
    _root, _binding_id, controller, device = host
    shown = meeting_capture_routes.read_meeting_capture()
    assert shown["notice_acknowledgement"] is None

    # The first start carries the acknowledgement, which is recorded for this device.
    _start(title="", agenda="")
    assert meeting_capture_routes.read_meeting_capture()["notice_acknowledgement"][
        "notice_sha256"
    ] == notice_sha256("en")
    meeting_capture_routes.stop_meeting_capture()
    companion_routes.finalize_companion_meeting_capture(_request())

    # The next start needs neither the notice nor a title.
    started = companion_routes.start_companion_meeting_capture(
        MeetingCaptureStartRequest.model_validate({"explicit_user_start": True}), _request()
    )["capture"]
    assert started["state"] == "recording" and device.is_open
    assert started["title"].startswith("Möte ")

    # Details are editable during the meeting.
    edited = meeting_capture_routes.update_meeting_capture_metadata(
        capture_controller.MeetingMetadataUpdate(title="Orion weekly", agenda="launch date")
    )["capture"]
    assert (edited["title"], edited["agenda"]) == ("Orion weekly", "launch date")
    meeting_capture_routes.stop_meeting_capture()

    markup = meeting_capture_controls_markup()
    script = meeting_capture_controls_script()
    assert 'data-testid="meeting-capture-notice-block"' in markup
    assert 'data-testid="meeting-capture-details"' in markup
    assert "noticeBlock.hidden = acknowledged;" in script
    assert "acknowledged = !!body.notice_acknowledgement;" in script
    assert "command('metadata'" in script


def test_capture_state_stays_readable_when_the_ledger_fails(
    host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review P1: a consent-ledger error never hides the running meeting's stop control."""
    _root, _binding_id, controller, _device = host
    _start()

    def ledger_down() -> None:
        raise RuntimeError("consent ledger unavailable")

    monkeypatch.setattr(controller, "notice_acknowledgement", ledger_down)
    shown = meeting_capture_routes.read_meeting_capture()
    assert "stop" in shown["capture"]["controls"]
    assert shown["notice_acknowledgement"] is None
    meeting_capture_routes.stop_meeting_capture()
    script = meeting_capture_controls_script()
    # Only the hash of the text on screen is ever sent, and a changed text is shown again.
    assert "payload.acknowledged_notice_sha256 = shownNoticeSha;" in script
    assert "current.sha256 !== shownNoticeSha" in script
