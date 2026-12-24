"""Direct meeting questions get a sourced, read-only answer on the S8 sidecar (#6709).

Retrieval runs through the real meeting bundle and ``retrieve`` call path; only the hybrid index
search underneath is replaced. Every answer is read back through both sidecar host routes:
``GET /api/companion/meeting-sidecar/{meeting_id}`` (Companion shell) and
``GET /api/canvas/sessions/{session_id}/meeting-sidecar/{meeting_id}`` (canvas Chat).
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import app.retrieval.capability as capability
from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.heimdal import meeting_ledger
from app.meeting_context import direct_question
from app.meeting_context.direct_question import (
    ComposedAnswer,
    answer_direct_question,
    ask_meeting_question,
)
from app.meeting_context.sidecar_cards import SIDECAR_BOARD, DirectAnswer, build_sidecar_view
from app.retrieval.hybrid import ScopedRetrieval

pytestmark = pytest.mark.not_pg

MEETING = "desk-meeting-6709"
CHAT_SESSION = "canvas-session-6709"
ORION_QUESTION = "What did we decide about Orion last week?"

BUDGET_NOTE = {
    "id": "art-budget",
    "doc_id": "doc-budget",
    "text": "Q3 budget review: travel spend is capped at 40k.",
    "score": 0.91,
    "source_ref": "Projects/Budget/Q3 review.md",
    "payload": {"title": "Q3 review"},
}
ORION_NOTE = {
    "id": "art-orion",
    "doc_id": "doc-orion",
    "text": "Orion: we agreed to move the launch to March after the vendor slipped.",
    "score": 0.88,
    "source_ref": "Projects/Orion/Weekly 2026-12-01.md",
    "payload": {"title": "Orion weekly"},
}


class Index:
    """Replaces only the hybrid index search under the real ``retrieve``."""

    def __init__(
        self, results: list[dict[str, Any]] | None = None, error: Exception | None = None
    ) -> None:
        self.results = results or []
        self.error = error
        self.calls = 0

    def __call__(self, query: str, **_: Any) -> ScopedRetrieval:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ScopedRetrieval(results=[dict(item) for item in self.results])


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
    SIDECAR_BOARD.clear()
    yield
    SIDECAR_BOARD.clear()


def _index(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Index:
    index = Index(**kwargs)
    monkeypatch.setattr(capability, "scoped_hybrid_search", index)
    return index


def _hosts() -> dict[str, Any]:
    companion = companion_routes.read_companion_meeting_sidecar(MEETING)
    chat = canvas_routes.read_meeting_sidecar(CHAT_SESSION, MEETING)
    assert chat["message"]["read_only"] is True
    return {
        "companion_shell": companion,
        "chat": chat["view"],
        "chat_text": chat["message"]["text"],
    }


def _only_answer(view: dict[str, Any]) -> dict[str, Any]:
    assert len(view["answers"]) == 1
    return view["answers"][0]


def test_unsourced_answer_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    # Retrieval works, but nothing it returns is about Orion: the answer is unsupported, not a guess.
    _index(monkeypatch, results=[BUDGET_NOTE])
    answer = ask_meeting_question(meeting_id=MEETING, question=ORION_QUESTION)
    assert answer.status == "unsupported"
    assert answer.text == "" and answer.sources == ()

    hosts = _hosts()
    for host in ("companion_shell", "chat"):
        shown = _only_answer(hosts[host])
        assert shown["status"] == "unsupported"
        assert shown["status_label"].startswith("Unsupported")
        assert shown["text"] == "" and shown["sources"] == []
        assert shown["question"] == ORION_QUESTION
    assert "Unsupported" in hosts["chat_text"] and "40k" not in hosts["chat_text"]

    # No hits at all is unsupported too.
    _index(monkeypatch, results=[])
    assert answer_direct_question(
        meeting_id=MEETING, question=ORION_QUESTION, now=datetime.now(UTC)
    ).status == ("unsupported")

    # A matching passage without a usable source link cannot support an answer.
    _index(monkeypatch, results=[{**ORION_NOTE, "source_ref": None}])
    assert answer_direct_question(
        meeting_id=MEETING, question=ORION_QUESTION, now=datetime.now(UTC)
    ).status == ("unsupported")

    # A composer citing something retrieval did not return fails the citation check; its text is dropped.
    _index(monkeypatch, results=[ORION_NOTE])

    def invents_a_source(_question: str, _hits: Any) -> ComposedAnswer:
        return ComposedAnswer(text="Orion was cancelled.", cited_ids=("art-orion", "art-made-up"))

    cited = answer_direct_question(
        meeting_id=MEETING,
        question=ORION_QUESTION,
        now=datetime.now(UTC),
        composer=invents_a_source,
    )
    assert (
        cited.status == "unsupported"
        and cited.reason == "citation_check_failed"
        and cited.text == ""
    )

    # The surface model itself refuses an unsourced answer shown as supported.
    with pytest.raises(ValueError):
        DirectAnswer(
            answer_id="a",
            meeting_id=MEETING,
            question=ORION_QUESTION,
            status="supported",
            text="Orion launches in March.",
            answered_at=datetime.now(UTC),
        )

    # With a matching, sourced note the answer is supported, quotes it and links it on both hosts.
    SIDECAR_BOARD.clear()
    supported = ask_meeting_question(meeting_id=MEETING, question=ORION_QUESTION)
    assert supported.status == "supported"
    assert "March" in supported.text
    hosts = _hosts()
    for host in ("companion_shell", "chat"):
        shown = _only_answer(hosts[host])
        assert shown["status"] == "supported" and shown["state"] == "live"
        assert [source["ref"] for source in shown["sources"]] == [
            "Projects/Orion/Weekly 2026-12-01.md"
        ]
    assert "Orion weekly" in hosts["chat_text"]

    # Past the bundle's stale_after a supported answer is shown as stale, not live.
    later = build_sidecar_view(
        (),
        meeting_id=MEETING,
        host="chat",
        now=datetime.now(UTC) + timedelta(seconds=121),
        gap_report={"received": [0]},
        answers=(supported,),
    )
    assert later.answers[0].state == "stale"


def test_answer_no_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _index(monkeypatch, results=[ORION_NOTE, BUDGET_NOTE])
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_PATH", str(vault))

    import app.memory_kv.store as memory_kv

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a direct answer must not record memory")

    monkeypatch.setattr(memory_kv, "remember", refuse)

    answer = ask_meeting_question(meeting_id=MEETING, question=ORION_QUESTION)
    assert answer.status == "supported"
    hosts = _hosts()
    for host in ("companion_shell", "chat"):
        view = hosts[host]
        assert view["read_only"] is True and view["actions"] == [] and view["audience"] == "private"
        assert "actions" not in _only_answer(view)

    # Nothing reached the vault, the outbox or the meeting ledger.
    assert list(vault.iterdir()) == []
    assert not (tmp_path / "outbox.jsonl").exists()
    assert not (tmp_path / "meeting-ledger.sqlite3").exists()

    # The answer path has no write, outbox, memory, speech or network import.
    source = Path(direct_question.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    forbidden = (
        "write",
        "outbox",
        "memory",
        "apply",
        "tts",
        "voice",
        "httpx",
        "requests",
        "socket",
        "urllib",
    )
    assert not [name for name in imported if any(part in name for part in forbidden)]


def test_unavailable_retrieval_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    index = _index(monkeypatch, error=RuntimeError("index unavailable"))
    composed: list[str] = []

    def composer(question: str, _hits: Any) -> ComposedAnswer:
        composed.append(question)
        return ComposedAnswer(text="Orion launches in March.", cited_ids=("art-orion",))

    answer = ask_meeting_question(meeting_id=MEETING, question=ORION_QUESTION, composer=composer)
    assert index.calls == 1
    assert composed == []
    assert answer.status == "withheld" and answer.reason == "retrieval_unavailable"
    assert answer.text == "" and answer.sources == ()

    hosts = _hosts()
    for host in ("companion_shell", "chat"):
        shown = _only_answer(hosts[host])
        assert shown["status"] == "withheld"
        assert shown["status_label"].startswith("Withheld")
        assert shown["text"] == "" and shown["sources"] == []
    assert "Withheld" in hosts["chat_text"] and "March" not in hosts["chat_text"]
