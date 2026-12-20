from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.knowledge.errors import KnowledgeWriteConflict
import app.knowledge.note_uuid as note_uuid


def test_worker_inbox_uuid_selector_preserves_configuration_failure(monkeypatch, tmp_path):
    from app.vault import paths
    from app.workers import outbox_worker
    monkeypatch.setattr(paths, "get_vault_inbox_dir_rel", lambda _: (_ for _ in ()).throw(ValueError("invalid configuration")))
    with pytest.raises(ValueError, match="invalid configuration"):
        outbox_worker._maybe_heal_uuid(tmp_path / "note.md", tmp_path)
    assert not note_uuid.inbox_uuid_heal_applies(tmp_path.parent / "outside.md", tmp_path)


def test_ensure_note_uuid_keeps_existing_uuid_without_write(monkeypatch, tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("---\nuuid: existing-uuid\n---\n\nBody\n", encoding="utf-8")
    calls: list[str] = []

    def _fake_write(
        path: Path,
        content: str,
        *,
        vault_root: Path | None = None,
        action: str = "ensure uuid",
        expected_version: str | None = None,
    ):  # type: ignore[no-untyped-def]
        calls.append(str(path))
        return None

    monkeypatch.setattr(note_uuid, "write_note_from_absolute", _fake_write)
    result = note_uuid.ensure_note_uuid(note, vault_root=tmp_path)
    assert result == "existing-uuid"
    assert calls == []


def test_ensure_note_uuid_writes_via_knowledge_port(monkeypatch, tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("Body\n", encoding="utf-8")
    captured: dict[str, str] = {}

    def _fake_write(
        path: Path,
        content: str,
        *,
        vault_root: Path | None = None,
        action: str = "ensure uuid",
        expected_version: str | None = None,
    ):  # type: ignore[no-untyped-def]
        captured["path"] = Path(path).resolve().relative_to(Path(path).anchor).as_posix()
        captured["content"] = content
        return None

    monkeypatch.setattr(note_uuid, "write_note_from_absolute", _fake_write)
    monkeypatch.setattr(note_uuid.DEFAULT_WRITE_GUARD, "assert_writes_allowed", lambda _: None)

    result = note_uuid.ensure_note_uuid(note, vault_root=tmp_path, preferred_uuid="fixed-uuid")
    assert result == "fixed-uuid"
    expected_path = note.resolve().relative_to(Path(note.anchor)).as_posix()
    assert captured["path"] == expected_path
    assert "uuid: fixed-uuid" in captured["content"]


def test_ensure_note_uuid_staged_conflict_never_returns_uninstalled_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    note = tmp_path / "note.md"
    original = "Body\n"
    note.write_text(original, encoding="utf-8")
    monkeypatch.setattr(
        note_uuid,
        "write_note_from_absolute",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            KnowledgeWriteConflict("rewritten note conflict staged")
        ),
    )
    monkeypatch.setattr(note_uuid.DEFAULT_WRITE_GUARD, "assert_writes_allowed", lambda _: None)

    with pytest.raises(KnowledgeWriteConflict, match="conflict staged"):
        note_uuid.ensure_note_uuid(
            note,
            vault_root=tmp_path,
            preferred_uuid="must-not-be-acknowledged",
        )

    assert note.read_text(encoding="utf-8") == original


def test_ensure_note_uuid_rejects_outside_vault_root_before_read_or_write(
    monkeypatch, tmp_path: Path
) -> None:
    vault = tmp_path / "vault"
    outside = tmp_path / "outside.md"
    vault.mkdir()
    outside.write_text("Body\n", encoding="utf-8")
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError))
    writes: list[Path] = []

    def _fake_write(path: Path, content: str, *, vault_root: Path | None = None):  # type: ignore[no-untyped-def]
        writes.append(path)
        return None

    monkeypatch.setattr(note_uuid, "write_note_from_absolute", _fake_write)

    try:
        note_uuid.ensure_note_uuid(outside, vault_root=vault)
    except ValueError:
        pass
    else:
        raise AssertionError("outside path was accepted")

    assert writes == []


@pytest.mark.parametrize(
    ("frontmatter", "expect_write"),
    [
        ("agent_maintained: true\nread_only: true\nauthority_role: derived\n", False),
        ("agent_maintained: true\nread_only: true\n", True),
        ("agent_maintained: true\nauthority_role: derived\n", True),
        ("read_only: true\nauthority_role: derived\n", True),
        ("agent_maintained: 'true'\nread_only: true\nauthority_role: derived\n", True),
    ],
)
def test_ensure_note_uuid_skips_only_read_only_derived_artifacts(
    monkeypatch, tmp_path: Path, frontmatter: str, expect_write: bool
) -> None:
    note = tmp_path / "note.md"
    note.write_text(f"---\n{frontmatter}---\nBody\n", encoding="utf-8")
    calls: list[str] = []

    def _fake_write(path: Path, content: str, **_kwargs: object) -> None:
        calls.append(content)

    monkeypatch.setattr(note_uuid, "write_note_from_absolute", _fake_write)
    monkeypatch.setattr(note_uuid.DEFAULT_WRITE_GUARD, "assert_writes_allowed", lambda _action: None)
    result = note_uuid.ensure_note_uuid(note, vault_root=tmp_path)
    assert bool(calls) is expect_write
    if not expect_write:
        # Stable, unpersisted, path-derived identity; a caller's resolved one wins.
        assert result == str(uuid.uuid5(note_uuid.VAULT_NOTE_UUID_NAMESPACE, "note.md"))
        assert note_uuid.ensure_note_uuid(note, vault_root=tmp_path) == result
        assert (
            note_uuid.ensure_note_uuid(note, vault_root=tmp_path, preferred_uuid="resolved-id")
            == "resolved-id"
        )
        assert calls == []
