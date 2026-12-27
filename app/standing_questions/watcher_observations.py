"""Interpret the watcher's read-only file observations for standing questions."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from app.expansion.create import SourceInput
from app.knowledge.profile_authority_store import is_profile_note_source
from app.standing_questions.evidence_matching import CandidateArtifact
from app.standing_questions.projection import iter_question_notes
from app.standing_questions.question_store import QUESTION_DIRECTORY
from scripts.yaml_roundtrip import load_frontmatter


def standing_question_tick_inputs(
    vault_root: Path, changed_observations: Iterable[tuple[Path, bytes]]
) -> tuple[list[Any], dict[str, Any]]:
    """Build the read-side SQ inputs at the existing vault-ingest boundary.

    The watcher already owns the changed-note read and is one of SQ-03's
    declared existing evidence streams.  This adapter does not write source
    notes or fetch external data; it supplies the match-then-refresh
    composition with changed candidates and the complete, already-read source
    map needed to re-draft a question without a second acquisition path.
    """


    candidates: list[CandidateArtifact] = []
    sources: dict[str, SourceInput] = {}

    def add_source(
        artifact_ref: str,
        provenance_ref: str,
        text: str,
        raw_bytes: bytes,
        note_path: str,
    ) -> None:
        content_hash = hashlib.sha256(raw_bytes).hexdigest()
        source = SourceInput(
            object_id=provenance_ref,
            note_path=note_path,
            text=text,
            review_state="reviewed",
            raw_bytes=raw_bytes,
        )
        sources[provenance_ref] = source
        sources[artifact_ref] = source
        sources[f"content://sha256/{content_hash}"] = source

    for path, raw_bytes in changed_observations:
        try:
            canonical_path = path.expanduser().resolve()
            if not canonical_path.is_relative_to(vault_root):
                continue
            relative = canonical_path.relative_to(vault_root)
            if relative.parts and relative.parts[0] == "questions":
                # Question notes are matcher targets, not evidence sources.
                # Their own edits must not self-seed the evidence log.
                continue
            text = raw_bytes.decode("utf-8")
            frontmatter, _body = load_frontmatter(text)
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(frontmatter, dict):
            continue
        note_uuid = frontmatter.get("uuid") or frontmatter.get("id")
        if is_profile_note_source(
            vault_root, relative.as_posix(), str(note_uuid) if note_uuid else None
        ):
            # GOVPROF-02 owns the later approved profile projection. Generic
            # watcher evidence must not expose proposal panels or profile text.
            continue
        scope = frontmatter.get("scope")
        if not isinstance(scope, str) or not scope.strip():
            # Scope is a hard matcher boundary; an unscoped source is not
            # guessed into a Question scope.
            continue
        artifact_ref = f"vault://{relative.as_posix()}"
        provenance_ref = f"outbox://ingest.vault.changed/{artifact_ref}"
        candidates.append(
            CandidateArtifact(
                artifact_ref=artifact_ref,
                source_stream="ingest.vault.changed",
                scope=scope,
                provenance_ref=provenance_ref,
                content=text,
                raw_bytes=raw_bytes,
                content_hash=hashlib.sha256(raw_bytes).hexdigest(),
            )
        )
        add_source(artifact_ref, provenance_ref, text, raw_bytes, relative.as_posix())

    try:
        question_notes = iter_question_notes(vault_root)
    except Exception:
        question_notes = []
    for _path, note in question_notes:
        for entry in note.get("evidence", []):
            artifact_ref = entry.get("artifact_ref")
            provenance_ref = entry.get("provenance_ref")
            if not isinstance(artifact_ref, str) or not isinstance(provenance_ref, str):
                continue
            if not artifact_ref.startswith("vault://"):
                continue
            try:
                relative = Path(artifact_ref[len("vault://") :])
                source_path = (vault_root / relative).resolve()
                if not source_path.is_relative_to(vault_root) or not source_path.is_file():
                    continue
                source_relative = source_path.relative_to(vault_root)
                if source_relative.parts and source_relative.parts[0] == "questions":
                    # Persisted evidence is replayed through this source map
                    # too; reapply the same canonical exclusion as changed
                    # paths so old self-references cannot return.
                    continue
                raw_bytes = source_path.read_bytes()
                text = raw_bytes.decode("utf-8")
                frontmatter, _body = load_frontmatter(text)
                note_uuid = (
                    frontmatter.get("uuid") or frontmatter.get("id")
                    if isinstance(frontmatter, dict)
                    else None
                )
                if is_profile_note_source(
                    vault_root,
                    source_relative.as_posix(),
                    str(note_uuid) if note_uuid else None,
                ):
                    # Exclude prior persisted evidence aliases too, not only
                    # newly changed Profile Notes.
                    continue
            except (OSError, UnicodeError, ValueError, RuntimeError):
                continue
            add_source(artifact_ref, provenance_ref, text, raw_bytes, relative.as_posix())

    return candidates, sources


def is_standing_question_note_path(path: Path, *, vault_root: Path) -> bool:
    """Whether a changed/deleted path is a canonical Question note in this vault."""


    try:
        candidate = path if path.is_absolute() else vault_root / path
        relative = candidate.expanduser().resolve().relative_to(vault_root.expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return (
        len(relative.parts) == 2
        and relative.parts[0] == QUESTION_DIRECTORY
        and relative.name.startswith("sq-")
        and relative.suffix == ".md"
    )
