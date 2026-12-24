"""Knowledge-owned note identity inspection and explicitly authorized repair."""

from __future__ import annotations

import uuid
from pathlib import Path

from app.knowledge.write_ops import read_note_text_with_version, write_note_from_absolute
from app.rebuildability.product_total_loss import parse_bounded_frontmatter
from app.write_guard import DEFAULT_WRITE_GUARD
from scripts.yaml_roundtrip import dump_frontmatter

# Namespace of the deterministic, path-derived recovery identity shared with
# ``app.ingest.vault_alpha`` for notes that carry no persisted ``uuid``.
VAULT_NOTE_UUID_NAMESPACE = uuid.UUID("b6b2d8b3-8f2a-4a75-9c65-4c4a0d36b3b8")


def _new_note_uuid() -> str:
    """Allocate a fresh note-identity UUID."""
    return str(uuid.uuid4())


def is_read_only_derived_artifact(frontmatter: dict[str, object]) -> bool:
    """Return whether a note is a byte-owned, read-only derived artifact."""
    return (
        frontmatter.get("agent_maintained") is True
        and frontmatter.get("read_only") is True
        and frontmatter.get("authority_role") == "derived"
    )


def inbox_uuid_heal_applies(note_path: Path, vault_root: Path) -> bool:
    """Return whether the ordinary inbox worker may consider UUID healing."""
    from app.vault.paths import get_vault_inbox_dir_rel

    try:
        relative = note_path.relative_to(vault_root)
    except Exception:
        return False
    inbox = Path(get_vault_inbox_dir_rel(vault_root))
    return relative.is_relative_to(inbox)


def resolve_read_only_derived_uuid(
    path: Path, *, vault_root: Path | str, preferred_uuid: str | None = None
) -> str:
    """Return a pure, stable identity for a UUID-less derived note.

    This is an inspection decision only. It never reads, heals, or writes the
    source note and is not authority for a durable mutation.
    """
    relative = path.resolve().relative_to(Path(vault_root).expanduser().resolve())
    return str(preferred_uuid or "").strip() or str(
        uuid.uuid5(VAULT_NOTE_UUID_NAMESPACE, relative.as_posix())
    )


def ensure_note_uuid(
    path: Path,
    *,
    vault_root: Path | str,
    preferred_uuid: str | None = None,
    write_action: str = "ensure uuid",
) -> str:
    """Explicitly heal a UUID-less note through the guarded CAS write port.

    Callers must choose this mutating operation deliberately. The text version
    read immediately before serialization is passed to the write port as the
    expected version, so a concurrent change cannot be acknowledged as healed.
    """
    resolved = Path(path).resolve()
    root = Path(vault_root).expanduser().resolve()
    resolved.relative_to(root)
    text, expected_version = read_note_text_with_version(resolved)
    frontmatter, body, _ = parse_bounded_frontmatter(text)
    existing = str(frontmatter.get("uuid") or "").strip()
    if existing:
        return existing
    candidate = str(preferred_uuid or "").strip()
    if is_read_only_derived_artifact(frontmatter):
        return resolve_read_only_derived_uuid(resolved, vault_root=root, preferred_uuid=candidate)
    if not candidate:
        candidate = _new_note_uuid()
    frontmatter["uuid"] = candidate
    DEFAULT_WRITE_GUARD.assert_writes_allowed(write_action)
    write_note_from_absolute(
        resolved,
        dump_frontmatter(frontmatter, body),
        vault_root=root,
        action=write_action,
        expected_version=expected_version,
    )
    return candidate


__all__ = [
    "VAULT_NOTE_UUID_NAMESPACE",
    "ensure_note_uuid",
    "inbox_uuid_heal_applies",
    "is_read_only_derived_artifact",
    "resolve_read_only_derived_uuid",
]
