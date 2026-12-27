"""Upgrade admission and operator recovery of pre-hash Standing Questions."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import ValidationError

from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.write_ops import read_note_text_with_version
from app.standing_questions import projection, question_store
from app.write_guard import WriteGuard, WritesBlockedError
from scripts.yaml_roundtrip import dump_frontmatter

HISTORICAL = b"Original observation\r\nVerbatim evidence\r\n"
DIGEST = hashlib.sha256(HISTORICAL).hexdigest()
LEGACY = {
    "artifact_ref": "vault://source.md",
    "source_stream": "ingest.vault.changed",
    "matched_at": "2026-07-11T11:00:00Z",
    "confidence_class": "high",
    "provenance_ref": "outbox://ingest.vault.changed/vault://source.md",
    "quoted_span": "Verbatim evidence",
}


def _legacy_note(vault: Path):
    store = question_store.QuestionStore(
        vault, write_guard=WriteGuard(snapshot_fn=lambda: {"state": "healthy"})
    )
    note, _ = store.create_question(
        text="Original question?", scope="work", registered_via="explicit"
    )
    path = vault / question_store.question_note_path(note["question_id"])
    note["evidence"] = [{**LEGACY, "content_hash": "a" * 64}, LEGACY]
    path.write_bytes(
        dump_frontmatter(note, "Human body").encode() + b"\r\n---\r\nExtra text\r\n\r\n"
    )
    (vault / "source.md").write_bytes(b"Changed source, same quote: Verbatim evidence")
    return store, note, path


def test_legacy_evidence_without_content_hash_is_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store, note, path = _legacy_note(tmp_path)
    healthy, _ = store.create_question(
        text="Another question?", scope="work", registered_via="explicit"
    )
    original, version = read_note_text_with_version(path)
    relative = path.relative_to(tmp_path).as_posix()
    rows = {relative: note}

    def replace_rows(notes, *, vault_binding_id):
        rows.clear()
        rows.update(notes)

    monkeypatch.setattr(projection, "_replace_projection_rows", replace_rows)
    with pytest.raises(projection.LegacyQuestionEvidenceError, match="content_hash") as blocked:
        projection.rebuild_standing_questions_projection(tmp_path)
    assert blocked.value.missing == {relative: (1,)}
    assert rows == {relative: note}
    assert [item for _, item in projection.iter_question_notes(tmp_path)] == [healthy]
    assert relative in caplog.text and "content_hash" in caplog.text
    assert LEGACY["quoted_span"] not in caplog.text
    assert path.read_bytes() == original.encode()
    with pytest.raises(ValidationError, match="content_hash"):
        store.read_question(note["question_id"])

    receipt = store.recover_legacy_evidence(
        note["question_id"], expected_version=version, observations={1: _observation()}
    )
    assert receipt.operation == question_store.WRITE_ACTION
    assert receipt.locator.path == relative
    assert receipt.outcome == "written"
    assert receipt.writer_identity == "standing_questions.legacy_evidence_recovery"
    assert path.read_bytes().split(b"---", 2)[2] == original.encode().split(b"---", 2)[2]
    restored = {**note, "evidence": [note["evidence"][0], {**LEGACY, "content_hash": DIGEST}]}
    assert store.read_question(note["question_id"]) == restored
    with pytest.raises(ValueError, match="exactly"):
        store.recover_legacy_evidence(
            note["question_id"],
            expected_version=read_note_text_with_version(path)[1],
            observations={1: _observation()},
        )
    with pytest.raises(ValidationError, match="content_hash"):
        store.update_system_fields(
            note["question_id"], {"evidence": [*restored["evidence"], LEGACY]}
        )
    for _ in range(2):
        result = projection.rebuild_standing_questions_projection(tmp_path)
        assert result.inserted == 2 and not result.skipped_invalid
        assert rows[relative] == restored


def _observation() -> question_store.HistoricalEvidence:
    return question_store.HistoricalEvidence(
        scope="work",
        artifact_ref=LEGACY["artifact_ref"],
        source_stream=LEGACY["source_stream"],
        provenance_ref=LEGACY["provenance_ref"],
        matched_at=LEGACY["matched_at"],
        raw_bytes=HISTORICAL,
        content_hash=DIGEST,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"raw_bytes": b"Changed source, same quote: Verbatim evidence"},
        {"content_hash": "0" * 64},
        {"scope": "other"},
        {"provenance_ref": "another-receipt"},
        {"artifact_ref": "vault://another.md"},
        {"source_stream": "other"},
        {"matched_at": "2026-07-11T12:00:00Z"},
        {"raw_bytes": b"wrong quote", "content_hash": hashlib.sha256(b"wrong quote").hexdigest()},
    ],
)
def test_unverified_history_is_not_backfilled(tmp_path: Path, change: dict) -> None:
    store, note, path = _legacy_note(tmp_path)
    before, version = read_note_text_with_version(path)
    with pytest.raises(ValueError, match="Unverified historical observation"):
        store.recover_legacy_evidence(
            note["question_id"],
            expected_version=version,
            observations={1: replace(_observation(), **change)},
        )
    assert path.read_bytes() == before.encode()


def test_recovery_is_complete_and_guarded(tmp_path: Path) -> None:
    store, note, path = _legacy_note(tmp_path)
    note["evidence"].append(
        {
            **LEGACY,
            "matched_at": "2026-08-01T10:00:00Z",
            "quoted_span": "Original observation\nVerbatim evidence",
        }
    )
    path.write_text(dump_frontmatter(note, "Original"), encoding="utf-8")
    before, version = read_note_text_with_version(path)
    observations = {
        1: _observation(),
        2: replace(_observation(), matched_at="2026-08-01T10:00:00Z"),
    }
    for inputs in (
        {1: _observation()},
        {0: _observation(), **observations},
        {**observations, 2: _observation()},
    ):
        with pytest.raises(ValueError):
            store.recover_legacy_evidence(
                note["question_id"], expected_version=version, observations=inputs
            )
    blocked = question_store.QuestionStore(
        tmp_path, write_guard=WriteGuard(snapshot_fn=lambda: {"state": "safe_mode"})
    )
    with pytest.raises(WritesBlockedError, match=question_store.WRITE_ACTION):
        blocked.recover_legacy_evidence(
            note["question_id"], expected_version=version, observations=observations
        )
    assert path.read_bytes() == before.encode()
    store.recover_legacy_evidence(
        note["question_id"], expected_version=version, observations=observations
    )
    assert [
        entry["content_hash"] for entry in store.read_question(note["question_id"])["evidence"]
    ] == ["a" * 64, DIGEST, DIGEST]


def test_recovery_conflicts_on_human_edits_before_or_during_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, note, path = _legacy_note(tmp_path)
    before, version = read_note_text_with_version(path)
    original_write = question_store.write_note_relative
    edited = before.encode() + b"Human edit\n"

    def concurrent_write(*args, **kwargs):
        path.write_bytes(edited)
        return original_write(*args, **kwargs)

    monkeypatch.setattr(question_store, "write_note_relative", concurrent_write)
    for _ in range(2):
        with pytest.raises(KnowledgeWriteConflict):
            store.recover_legacy_evidence(
                note["question_id"], expected_version=version, observations={1: _observation()}
            )
        assert path.read_bytes() == edited


def test_list_requires_recovery_even_when_projection_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from app.api.routes import standing_questions as routes

    _legacy_note(tmp_path)
    monkeypatch.setattr(routes, "_read_projection_rows", lambda _binding: [])
    with pytest.raises(HTTPException) as unavailable:
        routes._current_projection_rows(tmp_path, "binding")
    assert unavailable.value.status_code == 503
    assert unavailable.value.detail["error"] == "question_evidence_recovery_required"
    assert "source.md" not in str(unavailable.value.detail)


def test_recovery_refuses_a_nested_vault_and_another_question_id(tmp_path: Path) -> None:
    store, note, path = _legacy_note(tmp_path)
    other = {**note, "question_id": question_store.mint_question_id()}
    path.write_text(dump_frontmatter(other, "Another question"), encoding="utf-8")
    before, version = read_note_text_with_version(path)
    with pytest.raises(ValueError, match="identity"):
        store.recover_legacy_evidence(
            note["question_id"], expected_version=version, observations={1: _observation()}
        )
    marker = path.parent / "settings" / "vault.md"
    marker.parent.mkdir()
    marker.touch()
    with pytest.raises(ValueError, match="selected vault"):
        store.recover_legacy_evidence(
            note["question_id"], expected_version=version, observations={1: _observation()}
        )
    assert path.read_bytes() == before.encode()


def test_preflight_names_all_legacy_notes_but_isolates_other_invalid_files(tmp_path: Path) -> None:
    _, _, first = _legacy_note(tmp_path)
    _, note, second = _legacy_note(tmp_path)
    broken = tmp_path / question_store.question_note_path(question_store.mint_question_id())
    broken.write_text(
        dump_frontmatter({**note, "status": "invalid"}, "Malformed"), encoding="utf-8"
    )
    with pytest.raises(projection.LegacyQuestionEvidenceError) as error:
        projection.iter_question_notes(tmp_path, require_complete=True)
    assert error.value.missing == {
        path.relative_to(tmp_path).as_posix(): (1,) for path in (first, second)
    }
