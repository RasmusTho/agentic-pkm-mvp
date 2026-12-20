"""Compatibility exports for the Knowledge-owned artifact identity contract."""

from app.knowledge.artifact_identity import (
    ArtifactIdentity,
    inspect_note_artifact_identity,
    resolve_note_artifact_identity,
)

__all__ = [
    "ArtifactIdentity",
    "inspect_note_artifact_identity",
    "resolve_note_artifact_identity",
]
