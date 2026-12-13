"""Retention assessment after meeting finalization (#6791), through the real finalize path."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from app.heimdal import meeting_blocks, meeting_finalization, meeting_ledger, meeting_projection
from app.retention import meeting_trigger
from app.retention.assessor import LocalModelBinding
from app.retention.candidates import AssessmentEntry
from app.retention.candidates_view import configured_ledger_path
from app.retention.meeting_artifacts import (
    meeting_artifact_id,
    meeting_retention_ledger,
    parse_meeting_artifact_id,
)

pytestmark = pytest.mark.not_pg

SESSION = "mtg-6791"


class Model:
    """A fake local model that lets every class be a confident Low, and records its input."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, user_input: str, **_kwargs: Any) -> str:
        payload = json.loads(user_input)
        self.calls.append(payload)
        return json.dumps(
            {
                "score": 0.1,
                "confidence": 0.95,
                "rationale": "Easily replaced.",
                "evidence_ids": [item["evidence_id"] for item in payload["evidence"]],
                "evidence_conflict": False,
            }
        )


@pytest.fixture(autouse=True)
def _runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    for name in (
        "DATABASE_URL",
        "DB_DSN",
        "INSTANCE_VAULT_REGISTRY_PATH",
        "RETENTION_ASSESSOR_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    for name in ("LEDGER", "PROJECTION", "BLOCKS", "FINALIZATION"):
        monkeypatch.setenv(f"HEIMDAL_MEETING_{name}_PATH", str(tmp_path / f"{name}.sqlite3"))
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("HEIMDAL_MEETING_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RETENTION_LEDGER_PATH", str(tmp_path / "retention" / "ledger.jsonl"))


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Model:
    fake = Model()
    monkeypatch.setattr(
        "app.retention.assessor.local_model_from_env",
        lambda: LocalModelBinding(client=fake, model="local-test"),
    )
    return fake


def _finalize(session_id: str = SESSION, *, note: bool = False, segment: bool = False) -> dict:
    meeting_ledger.open_meeting_session(session_id=session_id, device_id="ipad-1")
    if segment:
        meeting_ledger._backend().insert_segment(
            meeting_ledger.SegmentRow(
                session_id=session_id,
                session_seq=0,
                receipt_id=str(uuid4()),
                content_sha256="a" * 64,
                raw_ref="raw:1",
                admitted_at=datetime.now(UTC),
                late=False,
            ),
            ingress_source=meeting_ledger.SOURCE_CROSS_DEVICE,
            device_id="ipad-1",
        )
    if note:
        meeting_blocks.apply_block_write(
            session_id=session_id,
            writer=meeting_blocks.WriterIdentity(
                kind=meeting_blocks.WRITER_USER_EDITOR, editor_identity="owner@ipad-1"
            ),
            action=meeting_blocks.ACTION_CREATE,
            block_id=str(uuid4()),
            block_type=meeting_blocks.TYPE_USER_NOTE,
            content="remember the budget",
            position=1,
        )
    meeting_ledger.close_meeting_session(session_id=session_id, final_seq_count=int(segment))
    return meeting_finalization.finalize_session(session_id)


def _join() -> None:
    import threading

    for thread in threading.enumerate():
        if thread.name.startswith("meeting-retention-"):
            thread.join(10)


def _entries() -> list[AssessmentEntry]:
    path = configured_ledger_path()
    assert path is not None
    return [e for e in meeting_retention_ledger(path).entries() if isinstance(e, AssessmentEntry)]


def test_finalization_assesses_existing_classes(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = meeting_projection.build_projection
    said = [{"kind": "segment", "seq": 0, "text": "We agreed on the plan."}]
    monkeypatch.setattr(
        meeting_projection, "build_projection", lambda sid: {**real(sid), "transcript": said}
    )
    result = _finalize(note=True, segment=True)
    _join()

    assert result["status"] == "finalized"
    entries = _entries()
    version = result["receipt"]["finalization_state"]
    assert {e.artifact_ref.version for e in entries} == {version}
    parsed = [parse_meeting_artifact_id(e.artifact_ref.artifact_id) for e in entries]
    assert sorted(p[1] for p in parsed if p) == [
        "meeting_notes",
        "meeting_raw_audio",
        "meeting_session_state",
        "meeting_transcript",
    ]
    assert all(e.assessment.outcome == "assessed" for e in entries)
    # Evidence is the class's own: the transcript excerpt reaches only the transcript, bounded
    # and without frontmatter.
    by_class = {call["artifact_class"]: json.dumps(call["evidence"]) for call in model.calls}
    assert "We agreed on the plan." in by_class["meeting_transcript"]
    assert "materialized_by" not in by_class["meeting_transcript"]
    assert "We agreed" not in by_class["meeting_raw_audio"]
    assert "remember the budget" in by_class["meeting_notes"]

    # A replayed finalization does not assess again before the review cadence.
    assert meeting_finalization.finalize_session(SESSION)["status"] == "replayed"
    _join()
    assert len(_entries()) == len(entries)


def test_meeting_without_notes_or_audio_has_no_such_assessment(model: Model) -> None:
    _finalize()
    _join()
    classes = {e.artifact_class for e in _entries()}
    assert classes == {"meeting_transcript", "meeting_session_state"}


def test_assessment_failure_does_not_affect_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    release = threading.Event()
    entered = threading.Event()

    def blocked(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        release.wait(10)
        raise RuntimeError("assessor exploded")

    monkeypatch.setattr(meeting_trigger, "run_meeting_retention", blocked)
    result = _finalize()  # returns while the assessment is still running
    assert entered.wait(5) and not release.is_set()
    assert result["status"] == "finalized"
    release.set()
    _join()

    # A failure to start the background work is isolated too.
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("no threads")

    monkeypatch.setattr(meeting_trigger, "schedule_meeting_retention", refuse)
    assert _finalize("mtg-other")["status"] == "finalized"


def test_unavailable_is_retried_when_due(monkeypatch: pytest.MonkeyPatch) -> None:
    _finalize()
    _join()
    first = _entries()
    assert first and {e.assessment.outcome for e in first} == {"unavailable"}
    path = configured_ledger_path()
    assert path is not None
    assert meeting_retention_ledger(path).candidates() == []

    # Not due yet: nothing is appended.
    assert meeting_trigger.run_meeting_retention(SESSION) == []

    # A day later another meeting reaches a working model: the earlier one is retried.
    fake = Model()
    monkeypatch.setattr(
        "app.retention.assessor.local_model_from_env",
        lambda: LocalModelBinding(client=fake, model="local-test"),
    )
    later = datetime.now(UTC) + timedelta(days=1, minutes=1)
    monkeypatch.setattr(meeting_trigger, "schedule_meeting_retention", lambda *_a: None)
    _finalize("mtg-second")
    added = meeting_trigger.run_meeting_retention("mtg-second", clock=lambda: later)

    retried = [
        e.artifact_ref.artifact_id
        for e in added
        if e.artifact_ref.artifact_id.endswith(f"/{SESSION}")
    ]
    assert meeting_artifact_id(SESSION, "meeting_transcript") in retried
    assert all(e.assessment.outcome == "assessed" for e in added)


def test_default_ledger_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(
        "INSTANCE_VAULT_REGISTRY_PATH", "/app/instance-state/agentic-pkm/vault-registry.md"
    )
    explicit = tmp_path / "retention" / "ledger.jsonl"
    assert configured_ledger_path() == explicit
    monkeypatch.delenv("RETENTION_LEDGER_PATH")
    assert configured_ledger_path() == Path(
        "/app/instance-state/agentic-pkm/retention/ledger.jsonl"
    )
    monkeypatch.delenv("INSTANCE_VAULT_REGISTRY_PATH")
    assert configured_ledger_path() is None
