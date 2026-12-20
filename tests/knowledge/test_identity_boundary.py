from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import app.knowledge.artifact_identity as artifact_identity_module
import app.knowledge.note_uuid as note_uuid_module
from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.semantic import KnowledgeSemanticOwner, SemanticValidationError
from app.rebuildability.product_total_loss import canonical_product_body_text


def _note(path: Path, frontmatter: str = "", body: str = "Body\n") -> bytes:
    text = f"---\n{frontmatter}---\n\n{body}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text.encode("utf-8")


def test_identity_lookup_and_explicit_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Knowledge callers inspect all identity states without implicit source repair."""
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_SOURCES_DIR_REL", "Sources")
    monkeypatch.setenv("VAULT_SYSTEM_DIR_REL", "System")

    missing = vault / "notes" / "missing.md"
    missing_bytes = _note(missing, "title: Missing\n")
    legacy = vault / "notes" / "legacy.md"
    legacy_bytes = _note(legacy, "id: legacy-id\n")
    recovered = vault / "Sources" / "retained.md"
    recovered_bytes = _note(recovered, "title: Retained\n")
    companion_uuid = "00000000-0000-0000-0000-000000000689"
    content_hash = hashlib.sha256(canonical_product_body_text("Body\n").encode()).hexdigest()
    _note(
        vault / "System" / "companions" / f"{companion_uuid}.md",
        f"uuid: {companion_uuid}\ntitle: Retained\ncontent_hash: {content_hash}\n",
    )
    conflicting = vault / "notes" / "conflicting.md"
    conflict_uuid = "00000000-0000-0000-0000-000000000688"
    conflicting_bytes = _note(conflicting, f"uuid: {conflict_uuid}\nid: legacy-b\n")

    missing_identity = artifact_identity_module.inspect_note_artifact_identity(
        artifact_path=missing,
        vault_root=vault,
        safe_note_path="notes/missing.md",
    )
    legacy_identity = artifact_identity_module.inspect_note_artifact_identity(
        artifact_path=legacy,
        vault_root=vault,
        safe_note_path="notes/legacy.md",
    )
    recovered_identity = artifact_identity_module.inspect_note_artifact_identity(
        artifact_path=recovered,
        vault_root=vault,
        safe_note_path="Sources/retained.md",
        allow_recovered_identity=True,
    )

    assert (missing_identity.artifact_id, missing_identity.identity_state) == (
        None,
        "unresolved_missing_uuid",
    )
    assert (legacy_identity.artifact_id, legacy_identity.identity_state) == (
        "legacy-id",
        "legacy_resolved",
    )
    assert recovered_identity.artifact_id == companion_uuid
    assert recovered_identity.identity_state == "recovered"
    duplicate_uuid = "00000000-0000-0000-0000-000000000690"
    _note(
        vault / "System" / "companions" / f"{duplicate_uuid}.md",
        f"uuid: {duplicate_uuid}\ntitle: Retained\ncontent_hash: {content_hash}\n",
    )
    ambiguous_identity = artifact_identity_module.inspect_note_artifact_identity(
        artifact_path=recovered,
        vault_root=vault,
        safe_note_path="Sources/retained.md",
        allow_recovered_identity=True,
    )
    assert ambiguous_identity.artifact_id == artifact_identity_module.resolve_read_only_derived_uuid(
        recovered, vault_root=vault
    )
    assert ambiguous_identity.identity_state == "recovered"
    conflicting_identity = artifact_identity_module.inspect_note_artifact_identity(
        artifact_path=conflicting,
        vault_root=vault,
        safe_note_path="notes/conflicting.md",
    )
    assert (conflicting_identity.artifact_id, conflicting_identity.identity_state) == (
        None,
        "conflicting",
    )
    assert missing.read_bytes() == missing_bytes
    assert legacy.read_bytes() == legacy_bytes
    assert recovered.read_bytes() == recovered_bytes
    assert conflicting.read_bytes() == conflicting_bytes

    duplicate_uuid = "00000000-0000-0000-0000-000000000687"
    _note(vault / "notes" / "one.md", f"uuid: {duplicate_uuid}\n")
    _note(vault / "notes" / "two.md", f"uuid: {duplicate_uuid}\n")
    owner = object.__new__(KnowledgeSemanticOwner)
    owner.root = vault.resolve()
    owner.target_binding_id = "test-binding"
    with pytest.raises(SemanticValidationError, match="identity"):
        owner._resolve_many({conflict_uuid})
    with pytest.raises(SemanticValidationError, match="ambiguous"):
        owner._resolve_many({duplicate_uuid})

    original = missing.read_bytes()
    captured: dict[str, object] = {}

    def fake_write(
        path: Path,
        content: str,
        *,
        vault_root: Path,
        action: str,
        expected_version: str,
        **_kwargs: object,
    ) -> None:
        captured.update(
            path=path,
            content=content,
            vault_root=vault_root,
            action=action,
            expected_version=expected_version,
        )

    monkeypatch.setattr(note_uuid_module, "write_note_from_absolute", fake_write)
    monkeypatch.setattr(
        note_uuid_module.DEFAULT_WRITE_GUARD, "assert_writes_allowed", lambda _: None
    )
    healed = note_uuid_module.ensure_note_uuid(
        missing,
        vault_root=vault,
        preferred_uuid="00000000-0000-0000-0000-000000000001",
        write_action="explicit identity repair",
    )

    assert healed == "00000000-0000-0000-0000-000000000001"
    assert captured["expected_version"] == hashlib.sha256(original).hexdigest()
    assert "uuid: 00000000-0000-0000-0000-000000000001" in str(captured["content"])
    assert missing.read_bytes() == original

    def deny_write(_action: str) -> None:
        raise RuntimeError("write guard denied identity repair")

    monkeypatch.setattr(note_uuid_module.DEFAULT_WRITE_GUARD, "assert_writes_allowed", deny_write)
    with pytest.raises(RuntimeError, match="write guard denied"):
        note_uuid_module.ensure_note_uuid(
            missing,
            vault_root=vault,
            preferred_uuid="00000000-0000-0000-0000-000000000003",
        )
    assert missing.read_bytes() == original

    # The compatibility function is still safe by default; repair is explicit.
    inspected_again = artifact_identity_module.resolve_note_artifact_identity(
        artifact_path=missing,
        vault_root=vault,
        safe_note_path="notes/missing.md",
    )
    assert inspected_again.identity_state == "unresolved_missing_uuid"
    assert missing.read_bytes() == original


def test_identity_repair_conflict_does_not_acknowledge_uninstalled_uuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = tmp_path / "note.md"
    original = _note(note)
    monkeypatch.setattr(
        note_uuid_module,
        "write_note_from_absolute",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            KnowledgeWriteConflict("expected version is stale")
        ),
    )
    monkeypatch.setattr(
        note_uuid_module.DEFAULT_WRITE_GUARD, "assert_writes_allowed", lambda _: None
    )

    with pytest.raises(KnowledgeWriteConflict, match="expected version"):
        note_uuid_module.ensure_note_uuid(
            note,
            vault_root=tmp_path,
            preferred_uuid="00000000-0000-0000-0000-000000000002",
        )
    assert note.read_bytes() == original
