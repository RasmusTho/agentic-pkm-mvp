"""Start, pause, resume and stop a desktop meeting from the Companion shell (#6770).

The routes run against the real capture adapter, session runner, ledger and governed finalization;
only the microphone (a fixture device), local ASR and retrieval are stand-ins.
"""

from __future__ import annotations

import functools
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.governance.meeting_capture_gate import notice_sha256
from app.meeting_context import capture_controller
from app.meeting_context.capture_controller import (
    MeetingCaptureController,
    MeetingCaptureStartRequest,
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
    return root, binding_id, controller, device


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
    shown = companion_routes.read_companion_meeting_capture()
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


def test_controls_and_governed_stop(host) -> None:
    root, _binding_id, controller, device = host
    meeting_id = _start()["meeting_id"]
    assert controller.pump(max_chunks=2) == 2

    paused = companion_routes.pause_companion_meeting_capture()["capture"]
    assert paused["state"] == "paused" and not device.is_open
    assert paused["controls"] == ["resume", "stop"]
    resumed = companion_routes.resume_companion_meeting_capture()["capture"]
    assert resumed["state"] == "recording" and device.is_open
    assert controller.pump(max_chunks=1) == 1
    controller.wait_idle()
    assert SIDECAR_BOARD.cards_for(meeting_id)

    before = _files(root)
    stopped = companion_routes.stop_companion_meeting_capture(_request())["capture"]
    assert stopped["state"] == "stopped" and not device.is_open
    assert stopped["closed"] is True and stopped["active"] is False
    receipt = stopped["finalization"]["receipt"]
    assert receipt["completeness"] == "complete"
    assert _files(root) - before == {receipt["artifact_refs"]["transcript"]}
    assert stopped["controls"] == ["start"]


def test_stop_without_authority_writes_nothing(host, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _binding_id, controller, device = host
    _start()
    assert controller.pump(max_chunks=1) == 1
    before = _files(root)

    # No vault selected on the shell: the microphone stops, but nothing is written.
    picker = companion_routes.VaultSelectionRequiredResponse.model_construct()
    with monkeypatch.context() as unselected:
        unselected.setattr(
            companion_routes, "_active_companion_vault_root_or_picker", lambda **_: picker
        )
        stopped = companion_routes.stop_companion_meeting_capture(_request())["capture"]
    assert stopped["state"] == "stopped" and not device.is_open
    assert stopped["finalization"] == {"status": "authority_required"}
    assert stopped["controls"] == ["stop"]
    assert _files(root) == before

    # Another vault's authority does not finalize this meeting either.
    with monkeypatch.context() as other:
        other.setattr(
            companion_routes, "_active_companion_vault_root_or_picker", lambda **_: root.parent
        )
        assert companion_routes.stop_companion_meeting_capture(_request())["capture"][
            "finalization"
        ] == {"status": "authority_required"}
    assert _files(root) == before

    # With the meeting's own vault selected, a later stop finalizes it.
    finalized = companion_routes.stop_companion_meeting_capture(_request())["capture"]
    assert finalized["finalization"]["receipt"]["completeness"] == "complete"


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
    """KD-00A90743F170: slow ASR must not delay pause or keep the microphone open."""
    _root, _binding_id, controller, device = host
    release = threading.Event()
    real_call = DesktopMeetingSession.__call__

    def slow_call(self: DesktopMeetingSession, chunk: Any) -> None:
        release.wait(timeout=10)
        real_call(self, chunk)

    monkeypatch.setattr(DesktopMeetingSession, "__call__", slow_call)
    _start()
    assert controller.pump(max_chunks=1) == 1  # returns while the session is still busy
    paused = companion_routes.pause_companion_meeting_capture()["capture"]
    assert paused["state"] == "paused" and not device.is_open
    release.set()
    controller.wait_idle()
    assert controller.status()["admitted_segments"] == 1


def test_shell_controls_view() -> None:
    markup = meeting_capture_controls_markup()
    script = meeting_capture_controls_script()
    assert 'data-testid="meeting-capture-notice"' in markup
    assert 'data-testid="meeting-capture-acknowledge"' in markup
    for command in ("start", "pause", "resume", "stop"):
        assert MEETING_CAPTURE_CONTROL_PATH_PATTERN.fullmatch(
            f"/api/companion/meeting-capture/{command}"
        )
    assert not MEETING_CAPTURE_CONTROL_PATH_PATTERN.fullmatch(
        "/api/companion/meeting-capture/delete"
    )
    assert "innerHTML" not in script


def test_shell_proxies_only_the_capture_commands() -> None:
    from companion_ui.workspace.serve_dev_page import make_handler

    class _Client:
        pass

    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    assert handler_cls.route_allowed("GET", "/api/companion/meeting-capture")
    for command in ("start", "pause", "resume", "stop"):
        assert handler_cls.route_allowed("POST", f"/api/companion/meeting-capture/{command}")
    assert not handler_cls.route_allowed("POST", "/api/companion/meeting-capture/finalize")
