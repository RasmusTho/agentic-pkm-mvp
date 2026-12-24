"""Compatibility exports for the Knowledge-owned note identity contract."""

from app.knowledge.note_uuid import (
    VAULT_NOTE_UUID_NAMESPACE,
    ensure_note_uuid,
    inbox_uuid_heal_applies,
    is_read_only_derived_artifact,
    resolve_read_only_derived_uuid,
)

__all__ = [
    "VAULT_NOTE_UUID_NAMESPACE",
    "ensure_note_uuid",
    "inbox_uuid_heal_applies",
    "is_read_only_derived_artifact",
    "resolve_read_only_derived_uuid",
]
