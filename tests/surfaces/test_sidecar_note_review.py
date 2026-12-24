"""Review and accept the post-meeting note proposal on both sidecar hosts (#6764).

Companion shell: ``/api/companion/meeting-sidecar/{meeting_id}/note-draft``,
``.../note-proposals`` and ``.../note-proposals/{proposal_id}/accept``. Canvas Chat: the same
three under ``/api/canvas/sessions/{session_id}/meeting-sidecar/{meeting_id}``. They run the
S10 functions (#6710) for real; only the finalization and consent lookups and the vault root are
pointed at a temporary vault.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.app import app
from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.heimdal import meeting_finalization
from app.meeting_context import note_proposal, note_review
from app.meeting_context.note_proposal import NOTE_PROPOSAL_STORE
from app.meeting_context.note_review import NoteAcceptRequest, NoteProposalRequest
from app.receipts import meeting_consent_receipts
from app.write_guard import WriteGuard
from companion_ui.workspace.serve_dev_page import make_handler

pytestmark = pytest.mark.not_pg

MEETING = "desk-meeting-6764"
CHAT_SESSION = "canvas-session-6764"
TRANSCRIPT = "Sources/Meetings/desktop-6764/transcript-cafe.md"
TRANSCRIPT_TEXT = """---
artifact_class: meeting_transcript
---
# Meeting transcript — desk-meeting-6764

**[0]** Welcome, let's look at Orion.

**[1]** We agreed to move the Orion launch to March.

**[2]** _[missing segment]_

**[3]** Who owns the vendor follow-up?

**[4]** Coffee is in the kitchen.
"""
RECEIPT = {
    "session_id": MEETING,
    "finalization_state": "cafe" * 16,
    "completeness": "needs_attention",
    "missing_seqs": [2],
    "artifact_refs": {"transcript": TRANSCRIPT},
}
CONSENT = {"session_id": MEETING, "notice_version": "d3-2026-12-03", "notice_language": "sv"}
REQUEST = SimpleNamespace(state=SimpleNamespace())


class _Client:
    pass


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    path = root / TRANSCRIPT
    path.parent.mkdir(parents=True)
    path.write_text(TRANSCRIPT_TEXT, encoding="utf-8")
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    # Each host resolves its own vault: the Companion's active selection, the Chat session's pin.
    monkeypatch.setitem(canvas_routes._sessions, CHAT_SESSION, SimpleNamespace(vault_root=root))
    monkeypatch.setattr(companion_routes, "_active_companion_vault_root_or_picker", lambda **_: root)
    monkeypatch.setattr(note_review, "_vault_root", lambda: None)
    monkeypatch.setattr(note_proposal, "_default_vault_root", lambda: root)
    monkeypatch.setattr(meeting_finalization, "latest_receipt", lambda _meeting, **_: RECEIPT)
    monkeypatch.setattr(
        meeting_consent_receipts, "get_meeting_consent_receipt", lambda _meeting, *_, **__: CONSENT
    )
    monkeypatch.setattr(
        note_proposal, "DEFAULT_WRITE_GUARD", WriteGuard(snapshot_fn=lambda: {"state": "healthy"})
    )
    NOTE_PROPOSAL_STORE.clear()
    yield root
    NOTE_PROPOSAL_STORE.clear()


def _files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _proposal_request(draft: dict[str, Any]) -> NoteProposalRequest:
    return NoteProposalRequest.model_validate(
        {
            "title": "Orion weekly",
            "items": [
                {key: item[key] for key in ("section", "text", "first_seq", "last_seq")}
                for item in draft["items"]
            ],
        }
    )


def test_review_no_write_until_accept(vault: Path, tmp_path: Path) -> None:
    before = _files(vault)
    draft = companion_routes.read_companion_meeting_note_draft(MEETING)
    proposal = companion_routes.create_companion_meeting_note_proposal(
        MEETING, _proposal_request(draft)
    )
    assert proposal["may_write"] is False
    assert proposal["consent"]["state"] == "acknowledged"
    assert "We agreed to move the Orion launch to March." in proposal["preview"]
    # Draft and proposal changed nothing; nothing reached the outbox.
    assert _files(vault) == before
    assert not (tmp_path / "outbox.jsonl").exists()

    outcome = companion_routes.accept_companion_meeting_note_proposal(
        MEETING, proposal["proposal_id"], NoteAcceptRequest(reviewed_by="note-reviewer"), REQUEST
    )
    assert outcome["status"] == "applied"
    assert outcome["authority_receipt"]["actor"] == "note-reviewer"
    assert outcome["authority_receipt"]["outcome"] == "applied"
    assert (vault / proposal["target_path"]).read_text(encoding="utf-8") == proposal["preview"]


def test_accept_uses_stored_proposal(vault: Path) -> None:
    draft = companion_routes.read_companion_meeting_note_draft(MEETING)
    proposal = companion_routes.create_companion_meeting_note_proposal(
        MEETING, _proposal_request(draft)
    )

    # Acceptance carries only the reviewer: a proposal body, target or items are refused.
    for forged in (
        {"proposal": {"target_path": "Elsewhere.md"}},
        {"target_path": "x.md"},
        {"items": []},
    ):
        with pytest.raises(ValidationError):
            NoteAcceptRequest.model_validate(forged)
    client = TestClient(app)
    url = (
        f"/api/companion/meeting-sidecar/{MEETING}/note-proposals/{proposal['proposal_id']}/accept"
    )
    assert client.post(url, json={"target_path": "Elsewhere.md"}).status_code == 422

    # Unknown ids, or a proposal addressed under another meeting, are not found.
    for meeting_id, proposal_id in (
        (MEETING, "meeting-note-000000000000"),
        ("another-meeting", proposal["proposal_id"]),
    ):
        with pytest.raises(HTTPException) as missing:
            companion_routes.accept_companion_meeting_note_proposal(
                meeting_id, proposal_id, NoteAcceptRequest(), REQUEST
            )
        assert missing.value.status_code == 404

    # The note written is exactly the server-built proposal, under the default local reviewer.
    outcome = companion_routes.accept_companion_meeting_note_proposal(
        MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
    )
    assert outcome["status"] == "applied"
    assert outcome["authority_receipt"]["actor"] == note_review.DEFAULT_REVIEWER
    stored = NOTE_PROPOSAL_STORE.get(MEETING, proposal["proposal_id"])
    assert (vault / outcome["target_path"]).read_text(encoding="utf-8") == stored.render()
    assert outcome["target_path"] == stored.target_path


def test_accept_replay_idempotent(vault: Path) -> None:
    draft = companion_routes.read_companion_meeting_note_draft(MEETING)
    proposal = companion_routes.create_companion_meeting_note_proposal(
        MEETING, _proposal_request(draft)
    )
    first = companion_routes.accept_companion_meeting_note_proposal(
        MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
    )
    after_first = _files(vault)
    replay = companion_routes.accept_companion_meeting_note_proposal(
        MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
    )
    assert first["status"] == "applied" and replay["status"] == "already_applied"
    assert replay["authority_receipt"] == first["authority_receipt"]
    # The replay left no extra file (no conflict artifact) in the vault.
    assert _files(vault) == after_first
    assert not any("_conflicts" in name for name in after_first)

    # Even without the store's memory, re-applying identical content writes nothing new.
    again = note_proposal.apply_meeting_note(
        NOTE_PROPOSAL_STORE.get(MEETING, proposal["proposal_id"]),
        actor="note-reviewer",
        vault_root=vault,
    )
    assert again.status == "already_applied"
    assert _files(vault) == after_first


def test_draft_links_segments(vault: Path) -> None:
    draft = companion_routes.read_companion_meeting_note_draft(MEETING)
    assert draft["transcript_ref"] == TRANSCRIPT
    assert [(item["section"], item["first_seq"], item["last_seq"]) for item in draft["items"]] == [
        ("decision", 1, 1),
        ("open_question", 3, 3),
    ]
    proposal = companion_routes.create_companion_meeting_note_proposal(
        MEETING, _proposal_request(draft)
    )
    link = TRANSCRIPT[:-3]
    assert f"[[{link}|segment 1]]" in proposal["preview"]
    assert f"[[{link}|segment 3]]" in proposal["preview"]

    # A span past the transcript's last segment is refused at once, without building its range.
    huge = NoteProposalRequest.model_validate(
        {"items": [{"section": "decision", "text": "x", "first_seq": 0, "last_seq": 10**12}]}
    )
    started = time.monotonic()
    with pytest.raises(HTTPException) as refused:
        companion_routes.create_companion_meeting_note_proposal(MEETING, huge)
    assert refused.value.status_code == 409
    assert time.monotonic() - started < 1.0
    # A span over the gap is refused too.
    gap = NoteProposalRequest.model_validate(
        {"items": [{"section": "decision", "text": "x", "first_seq": 2, "last_seq": 2}]}
    )
    with pytest.raises(HTTPException) as gap_refused:
        companion_routes.create_companion_meeting_note_proposal(MEETING, gap)
    assert gap_refused.value.status_code == 409


def test_review_on_both_hosts(vault: Path) -> None:
    draft = canvas_routes.read_meeting_note_draft(CHAT_SESSION, MEETING)
    assert len(draft["items"]) == 2
    proposal = canvas_routes.create_meeting_note_proposal(
        CHAT_SESSION, MEETING, _proposal_request(draft)
    )
    assert proposal["message"]["read_only"] is True
    assert proposal["message"]["text"] == proposal["preview"]
    outcome = canvas_routes.accept_meeting_note_proposal(
        CHAT_SESSION, MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
    )
    assert outcome["status"] == "applied"
    assert (vault / outcome["target_path"]).is_file()

    # The Chat host keeps the sidecar gates: an open session, canvas enabled.
    with pytest.raises(HTTPException) as missing:
        canvas_routes.read_meeting_note_draft("no-such-session", MEETING)
    assert missing.value.status_code == 404

    # The shell's dev proxy forwards exactly the three review routes.
    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    base = f"/api/companion/meeting-sidecar/{MEETING}"
    assert handler_cls.route_allowed("GET", base + "/note-draft")
    assert handler_cls.route_allowed("POST", base + "/note-proposals")
    assert handler_cls.route_allowed(
        "POST", base + "/note-proposals/meeting-note-0123456789ab/accept"
    )
    assert not handler_cls.route_allowed("POST", base + "/note-draft")
    assert not handler_cls.route_allowed("POST", base + "/note-proposals/../accept")
    assert not handler_cls.route_allowed("DELETE", base + "/note-proposals")

    # The shell card renders only with textContent and saves only on the explicit Save note button.
    from companion_ui.workspace.meeting_note_review_view import meeting_note_review_script

    script = meeting_note_review_script()
    assert "innerHTML" not in script
    assert script.count("/accept'") == 1 and "acceptButton.addEventListener('click'" in script


def test_accept_concurrent_hosts_write_once(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both hosts accepting one proposal at once write one note and share one receipt."""
    draft = companion_routes.read_companion_meeting_note_draft(MEETING)
    proposal = companion_routes.create_companion_meeting_note_proposal(
        MEETING, _proposal_request(draft)
    )
    real_apply = note_proposal.apply_meeting_note
    entered = threading.Event()
    applies: list[str] = []

    def slow_apply(*args: Any, **kwargs: Any) -> Any:
        applies.append("apply")
        entered.set()
        time.sleep(0.2)  # hold the first acceptance inside APPLY while the second arrives
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(note_proposal, "apply_meeting_note", slow_apply)
    results: list[dict[str, Any]] = []

    def shell() -> None:
        results.append(
            companion_routes.accept_companion_meeting_note_proposal(
                MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
            )
        )

    first = threading.Thread(target=shell)
    first.start()
    assert entered.wait(5)
    results.append(
        canvas_routes.accept_meeting_note_proposal(
            CHAT_SESSION, MEETING, proposal["proposal_id"], NoteAcceptRequest(), REQUEST
        )
    )
    first.join(5)

    assert applies == ["apply"]
    assert sorted(result["status"] for result in results) == ["already_applied", "applied"]
    assert results[0]["authority_receipt"] == results[1]["authority_receipt"]
    notes = [name for name in _files(vault) if name != TRANSCRIPT]
    assert notes == [proposal["target_path"]]
