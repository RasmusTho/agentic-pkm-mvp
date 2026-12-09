"""One notice acknowledgement per device and optional, editable meeting metadata (#6774)."""

from __future__ import annotations

import functools

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.governance.meeting_capture_gate import notice_sha256
from app.heimdal import consent_ledger
from app.heimdal.desktop_capture_start import CaptureStartRefused
from app.meeting_context.capture_controller import MeetingCaptureController
from app.meeting_context.desktop_session import DesktopMeetingSession
from app.meeting_context.notice_acknowledgement import (
    NoticeAcknowledgementMismatch,
    current_notice_acknowledgement,
    record_notice_acknowledgement,
)
from app.receipts import meeting_consent_receipts
from app.write_guard import WriteGuard
from tests.meeting.test_desktop_session import (  # noqa: F401 - pytest fixtures
    DEVICE,
    SEGMENT_SECONDS,
    runtime,
    transcript_authority,
)
from tests.meeting.test_meeting_journey import SCRIPT, FixtureAudioInput

pytestmark = pytest.mark.not_pg


@pytest.fixture(autouse=True)
def _fresh_consent_ledger():
    consent_ledger.reset_memory_consent_ledger()
    yield
    consent_ledger.reset_memory_consent_ledger()


@pytest.fixture
def controller(transcript_authority, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    root, binding_id, _authorize = transcript_authority
    monkeypatch.setattr(
        meeting_consent_receipts,
        "DEFAULT_WRITE_GUARD",
        WriteGuard(snapshot_fn=lambda: {"state": "healthy"}),
    )
    host = MeetingCaptureController(
        input_factory=lambda: FixtureAudioInput(SCRIPT),
        session_factory=functools.partial(DesktopMeetingSession, segment_seconds=SEGMENT_SECONDS),
        device_id=lambda: DEVICE,
        run_pump=False,
    )
    return host, root, binding_id


def _start(host, root, binding_id, **overrides):
    command = {
        "explicit_user_start": True,
        "notice_language": None,
        "acknowledged_notice_sha256": None,
        "title": "",
        "agenda": "",
    }
    command.update(overrides)
    return host.start(**command, vault_root=root, vault_binding_id=binding_id)


def test_acknowledge_once_per_device(controller, monkeypatch: pytest.MonkeyPatch) -> None:
    host, root, binding_id = controller
    # Never acknowledged: a start without the notice is refused and opens nothing.
    with pytest.raises(CaptureStartRefused) as refused:
        _start(host, root, binding_id)
    assert "notice_not_acknowledged" in refused.value.decision.refusals
    assert host.status()["active"] is False

    # A stale or altered hash is never recorded.
    with pytest.raises(NoticeAcknowledgementMismatch):
        record_notice_acknowledgement(
            device_id=DEVICE, notice_language="sv", notice_sha256=notice_sha256("en")
        )
    assert current_notice_acknowledgement(DEVICE) is None

    # The device's route records the acknowledgement once; a repeat is idempotent.
    client = TestClient(app, client=("127.0.0.1", 50000))
    for _ in range(2):
        response = client.post(
            "/api/heimdal/meeting/device/acknowledge",
            json={
                "device_id": DEVICE,
                "notice_language": "sv",
                "notice_sha256": notice_sha256("sv"),
            },
        )
        assert response.status_code == 200, response.text
    grants = consent_ledger.list_active_grants(scope=f"meeting_notice:{DEVICE}")
    assert len(grants) == 1
    shown = client.get("/api/heimdal/meeting/device/notice", params={"device_id": DEVICE}).json()
    assert shown["notice_acknowledgement"]["notice_sha256"] == notice_sha256("sv")
    assert (
        client.get("/api/heimdal/meeting/device/notice", params={"device_id": "other-mac"}).json()[
            "notice_acknowledgement"
        ]
        is None
    )
    stale = client.post(
        "/api/heimdal/meeting/device/acknowledge",
        json={"device_id": DEVICE, "notice_language": "sv", "notice_sha256": "0" * 64},
    )
    assert stale.status_code == 409

    # Later starts need no notice in the command, and still write their consent receipt.
    started = _start(host, root, binding_id)
    assert started["state"] == "recording"
    host.stop()

    # A changed notice text no longer counts: the device must acknowledge again.
    from app.governance import meeting_capture_gate

    monkeypatch.setitem(meeting_capture_gate.NOTICE_TEXT, "sv", "Ny text.")
    assert current_notice_acknowledgement(DEVICE) is None
    host2 = MeetingCaptureController(
        input_factory=lambda: FixtureAudioInput(SCRIPT),
        session_factory=functools.partial(DesktopMeetingSession, segment_seconds=SEGMENT_SECONDS),
        device_id=lambda: DEVICE,
        run_pump=False,
    )
    with pytest.raises(CaptureStartRefused):
        _start(host2, root, binding_id)


def test_metadata_optional_and_editable(controller) -> None:
    host, root, binding_id = controller
    record_notice_acknowledgement(
        device_id=DEVICE, notice_language="en", notice_sha256=notice_sha256("en")
    )
    started = _start(host, root, binding_id)
    assert started["title"].startswith("Möte ") and started["agenda"] == ""

    edited = host.update_metadata(title="Orion weekly", agenda="launch date")
    assert (edited["title"], edited["agenda"]) == ("Orion weekly", "launch date")
    meeting_id = edited["meeting_id"]
    assert host.meeting_title(meeting_id) == "Orion weekly"

    host.pump(max_chunks=50)
    host.wait_idle()
    host.stop()
    after = host.update_metadata(title="", agenda="decided: ship")
    assert after["title"].startswith("Möte ") and after["agenda"] == "decided: ship"
    assert host.meeting_title("another-meeting") is None


def test_ledger_failure_opens_no_microphone(controller, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review P1: the acknowledgement is recorded before the input opens, so a ledger failure
    leaves nothing recording and the next start still works."""
    from app.meeting_context import capture_controller as controller_module

    host, root, binding_id = controller
    opened: list[FixtureAudioInput] = []

    def fixture_input() -> FixtureAudioInput:
        opened.append(FixtureAudioInput(SCRIPT))
        return opened[-1]

    host._input_factory = fixture_input

    def ledger_down(**_kwargs):
        raise RuntimeError("consent ledger unavailable")

    monkeypatch.setattr(controller_module, "record_notice_acknowledgement", ledger_down)
    with pytest.raises(RuntimeError):
        _start(
            host,
            root,
            binding_id,
            notice_language="en",
            acknowledged_notice_sha256=notice_sha256("en"),
        )
    assert not any(device.is_open for device in opened)
    assert host.status()["active"] is False
