"""End-to-end meeting journey over fixture audio (issue #6768; parent #6699 acceptance path).

Capture → admission → local ASR → cards on both sidecar hosts → a direct question → stop →
finalized transcript → note draft → proposal → governed acceptance. Every slice runs for real
through its production entry point. Only the external engines are stubbed at their existing seams:
the ASR engine (``app.media.transcribe.run_asr``), the hybrid index search, and a fake local audio
device.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.governance.meeting_capture_gate import CaptureStartRequest, notice_sha256
from app.heimdal.desktop_audio_capture import CaptureState, DesktopAudioCapture
from app.meeting_context import note_proposal
from app.meeting_context.desktop_session import DesktopMeetingSession, MeetingMetadata
from app.meeting_context.note_review import (
    NoteAcceptRequest,
    NoteProposalRequest,
    accept_note_proposal,
    create_note_proposal,
    read_note_draft,
)
from app.meeting_context.sidecar_cards import MeetingQuestionRequest
from app.receipts import meeting_consent_receipts
from app.write_guard import WriteGuard
from tests.meeting.test_desktop_session import (  # noqa: F401 - pytest fixtures
    DEVICE,
    SEGMENT_SECONDS,
    _speech,
    runtime,
    transcript_authority,
)

pytestmark = pytest.mark.not_pg

SCRIPT = (
    "Welcome, this is the Orion weekly.",
    "We agreed to move the Orion launch to March.",
    "Who owns the vendor follow-up?",
)


class FixtureAudioInput:
    """A local device stand-in that plays the fixture script, one segment per read."""

    source_name = "Fixture microphone"

    def __init__(self, script: tuple[str, ...]) -> None:
        self._chunks = [_speech(line) for line in script]
        self.is_open = False

    def open(self) -> None:
        self.is_open = True

    def read(self) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def close(self) -> None:
        self.is_open = False


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


def test_fixture_audio_journey(transcript_authority, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    root, binding_id, authorize = transcript_authority
    healthy = WriteGuard(snapshot_fn=lambda: {"state": "healthy"})
    monkeypatch.setattr(meeting_consent_receipts, "DEFAULT_WRITE_GUARD", healthy)
    monkeypatch.setattr(note_proposal, "DEFAULT_WRITE_GUARD", healthy)
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    chat_session = "canvas-journey"
    monkeypatch.setitem(canvas_routes._sessions, chat_session, object())
    before = _files(root)

    # 1. Explicit start behind the consent gate; the fixture device plays the meeting.
    meeting_id = str(uuid4())
    session = DesktopMeetingSession(
        session_id=meeting_id,
        device_id=DEVICE,
        metadata=MeetingMetadata(title="Orion weekly"),
        segment_seconds=SEGMENT_SECONDS,
    )
    capture = DesktopAudioCapture(FixtureAudioInput(SCRIPT), sink=session, vault_root=root)
    capture.subscribe(session.on_capture_state)
    capture.start(
        CaptureStartRequest(
            session_id=meeting_id,
            device_id=DEVICE,
            explicit_user_start=True,
            notice_language="en",
            acknowledged_notice_sha256=notice_sha256("en"),
        )
    )
    assert capture.pump(max_chunks=len(SCRIPT)) == len(SCRIPT)
    assert session.admitted_segments == len(SCRIPT)

    # 2. Private, source-linked cards on both hosts.
    shell_view = companion_routes.read_companion_meeting_sidecar(meeting_id)
    chat_view = canvas_routes.read_meeting_sidecar(chat_session, meeting_id)["view"]
    for view in (shell_view, chat_view):
        assert [card["headline"] for card in view["cards"]] == ["Orion weekly"]
        assert view["read_only"] is True

    # 3. A direct question during the meeting is answered from the notes.
    asked = companion_routes.ask_companion_meeting_question(
        meeting_id, MeetingQuestionRequest(question="When is the Orion launch?")
    )
    assert asked["answer"]["status"] == "supported"

    # 4. Stop ends capture, closes the session and finalizes the transcript.
    capture.stop()
    assert capture.status().state is CaptureState.STOPPED
    assert session.close() == len(SCRIPT)
    finalized = session.finalize(vault_root=root, vault_binding_id=binding_id, authorize=authorize)
    assert finalized["receipt"]["completeness"] == "complete"
    transcript_ref = finalized["receipt"]["artifact_refs"]["transcript"]

    # 5. Review after the meeting: draft → proposal (writes nothing) → explicit acceptance.
    draft = read_note_draft(meeting_id, vault_root=root)
    assert [(item["section"], item["first_seq"]) for item in draft["items"]] == [
        ("decision", 1),
        ("open_question", 2),
    ]
    after_finalize = _files(root)
    proposal = create_note_proposal(
        meeting_id,
        NoteProposalRequest.model_validate(
            {
                "title": "Orion weekly",
                "items": [
                    {key: item[key] for key in ("section", "text", "first_seq", "last_seq")}
                    for item in draft["items"]
                ],
            }
        ),
        vault_root=root,
    )
    assert _files(root) == after_finalize
    assert proposal["consent"]["state"] == "acknowledged"
    outcome = accept_note_proposal(
        meeting_id,
        proposal["proposal_id"],
        NoteAcceptRequest(reviewed_by="note-reviewer"),
        vault_root=root,
    )
    assert outcome["status"] == "applied"
    note = (root / outcome["target_path"]).read_text(encoding="utf-8")
    assert f"[[{transcript_ref[:-3]}|segment 1]]" in note

    # The meeting wrote only its own artifacts: consent receipt, finalized transcript, note.
    written = _files(root) - before
    assert transcript_ref in written and outcome["target_path"] in written
    others = written - {transcript_ref, outcome["target_path"]}
    assert others and all("consent" in name for name in others), sorted(written)
