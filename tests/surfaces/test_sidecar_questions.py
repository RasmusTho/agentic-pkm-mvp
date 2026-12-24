"""Ask a direct meeting question from the private sidecar on both hosts (#6763).

The Companion shell asks through ``POST /api/companion/meeting-sidecar/{meeting_id}/questions``
and canvas Chat through
``POST /api/canvas/sessions/{session_id}/meeting-sidecar/{meeting_id}/questions``. Both run the
S9 answer path (#6709); only the hybrid index search under the real ``retrieve`` is replaced.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.retrieval.capability as capability
from app.api.app import app
from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.heimdal import meeting_ledger
from app.meeting_context.sidecar_cards import SIDECAR_BOARD, MeetingQuestionRequest
from app.retrieval.hybrid import ScopedRetrieval
from companion_ui.workspace.meeting_sidecar_view import MEETING_SIDECAR_ENDPOINT_PREFIX
from companion_ui.workspace.serve_dev_page import make_handler

pytestmark = pytest.mark.not_pg

MEETING = "desk-meeting-6763"
CHAT_SESSION = "canvas-session-6763"
ORION_NOTE = {
    "id": "art-orion",
    "doc_id": "doc-orion",
    "text": "Orion: we agreed to move the launch to March after the vendor slipped.",
    "score": 0.88,
    "source_ref": "Projects/Orion/Weekly 2026-12-01.md",
    "payload": {"title": "Orion weekly"},
}


class _Client:
    pass


@pytest.fixture(autouse=True)
def _hosts_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("HEIMDAL_MEETING_LEDGER_PATH", str(tmp_path / "meeting-ledger.sqlite3"))
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    monkeypatch.setitem(canvas_routes._sessions, CHAT_SESSION, object())
    report = {"session_id": MEETING, "received": [0, 1], "missing": [], "needs_attention": []}
    monkeypatch.setattr(meeting_ledger, "build_gap_report", lambda _session_id: report)
    monkeypatch.setattr(
        capability,
        "scoped_hybrid_search",
        lambda _query, **_: ScopedRetrieval(results=[dict(ORION_NOTE)]),
    )
    SIDECAR_BOARD.clear()
    yield
    SIDECAR_BOARD.clear()


def _ask(question: str) -> MeetingQuestionRequest:
    return MeetingQuestionRequest(question=question)


def test_question_answered_on_both_hosts() -> None:
    shell = companion_routes.ask_companion_meeting_question(
        MEETING, _ask("What did we decide about Orion?")
    )
    assert shell["answer"]["status"] == "supported"
    assert "March" in shell["answer"]["text"]

    chat = canvas_routes.ask_meeting_sidecar_question(
        CHAT_SESSION, MEETING, _ask("  Is Orion still on the March date?  ")
    )
    assert chat["answer"]["question"] == "Is Orion still on the March date?"
    assert chat["message"]["read_only"] is True and chat["message"]["role"] == "assistant"
    assert "Is Orion still on the March date?" in chat["message"]["text"]

    # Both answers show on both hosts' sidecar reads.
    companion_view = companion_routes.read_companion_meeting_sidecar(MEETING)
    chat_view = canvas_routes.read_meeting_sidecar(CHAT_SESSION, MEETING)["view"]
    for view in (companion_view, chat_view):
        questions = {answer["question"] for answer in view["answers"]}
        assert questions == {"What did we decide about Orion?", "Is Orion still on the March date?"}
        assert view["read_only"] is True and view["actions"] == []

    # The Chat host keeps the S8 gates: an open session, canvas enabled.
    with pytest.raises(HTTPException) as missing:
        canvas_routes.ask_meeting_sidecar_question("no-such-session", MEETING, _ask("Orion?"))
    assert missing.value.status_code == 404

    # The shell's dev proxy forwards only the question POST, not a POST to the card read.
    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    assert handler_cls.route_allowed(
        "POST", MEETING_SIDECAR_ENDPOINT_PREFIX + MEETING + "/questions"
    )
    assert not handler_cls.route_allowed("POST", MEETING_SIDECAR_ENDPOINT_PREFIX + MEETING)
    assert not handler_cls.route_allowed("POST", MEETING_SIDECAR_ENDPOINT_PREFIX + "a/b/questions")


def test_question_no_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_PATH", str(vault))

    import app.memory_kv.store as memory_kv

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a direct question must not record memory")

    monkeypatch.setattr(memory_kv, "remember", refuse)

    companion_routes.ask_companion_meeting_question(
        MEETING, _ask("What did we decide about Orion?")
    )
    canvas_routes.ask_meeting_sidecar_question(CHAT_SESSION, MEETING, _ask("Orion launch date?"))

    assert list(vault.iterdir()) == []
    assert not (tmp_path / "outbox.jsonl").exists()
    assert not (tmp_path / "meeting-ledger.sqlite3").exists()

    # The question routes are POST-only and the sidecar read stays GET-only.
    def methods(router: Any, suffix: str) -> set[str]:
        return {
            method
            for route in router.routes
            if isinstance(route, APIRoute) and route.path.endswith(suffix)
            for method in route.methods
        }

    assert methods(companion_routes.router, "/meeting-sidecar/{meeting_id}/questions") == {"POST"}
    assert methods(canvas_routes.router, "/meeting-sidecar/{meeting_id}/questions") == {"POST"}
    assert methods(companion_routes.router, "/meeting-sidecar/{meeting_id}") == {"GET"}


def test_question_validated() -> None:
    for bad in ("", "   ", "x" * 501):
        with pytest.raises(ValidationError):
            MeetingQuestionRequest(question=bad)
    with pytest.raises(ValidationError):
        MeetingQuestionRequest.model_validate({"question": "Orion?", "speak": True})
    assert MeetingQuestionRequest(question="x" * 500).question == "x" * 500

    # Through the real app the shell route answers 422 and publishes nothing.
    client = TestClient(app)
    url = f"/api/companion/meeting-sidecar/{MEETING}/questions"
    for body in ({"question": ""}, {"question": "x" * 501}, {}):
        assert client.post(url, json=body).status_code == 422
    assert SIDECAR_BOARD.answers_for(MEETING) == ()
    ok = client.post(url, json={"question": "What did we decide about Orion?"})
    assert ok.status_code == 200 and ok.json()["answer"]["status"] == "supported"
