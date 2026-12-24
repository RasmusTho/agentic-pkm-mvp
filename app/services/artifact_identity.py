"""Compatibility exports for the Knowledge-owned artifact identity contract."""

from app.knowledge.artifact_identity import (
    ArtifactIdentity,
    inspect_note_artifact_identity,
    resolve_note_artifact_identity,
)
from app.knowledge.note_uuid import ensure_note_uuid

__all__ = [
    "ArtifactIdentity",
    "ensure_note_uuid",
    "inspect_note_artifact_identity",
    "resolve_note_artifact_identity",
]
