"""Knowledge-owned artifact identity inspection and explicit UUID healing."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.knowledge.errors import KnowledgeAtomicExchangeNotApplied, KnowledgeWriteConflict
from app.knowledge.multiwriter import NoteClass, WriteOperation, classify_note_in_vault
from app.knowledge.note_uuid import (
    VAULT_NOTE_UUID_NAMESPACE,
    ensure_note_uuid,
    resolve_read_only_derived_uuid,
)
from app.rebuildability.product_total_loss import canonical_product_body_text
from app.vault.paths import get_vault_sources_dir_rel, get_vault_system_dir_rel
from scripts.yaml_roundtrip import load_frontmatter


@dataclass(frozen=True)
class ArtifactIdentity:
    artifact_id: str | None
    artifact_kind: str
    note_path: str
    identity_source: str
    identity_state: str
    companion_of: str | None = None
    owns_identity: bool = True


def inspect_note_artifact_identity(
    *,
    artifact_path: Path,
    vault_root: Path,
    safe_note_path: str,
    body: str | None = None,
    allow_recovered_identity: bool = False,
) -> ArtifactIdentity:
    """Inspect an artifact identity without healing or changing source bytes."""
    companion_identity = _companion_identity(vault_root=vault_root, safe_note_path=safe_note_path)
    if companion_identity is not None:
        return companion_identity

    resolved_root = Path(vault_root).expanduser().resolve()
    contained_artifact_path = _contained_artifact_path(resolved_root, safe_note_path)
    raw_text = body if body is not None else contained_artifact_path.read_text(encoding="utf-8")
    frontmatter, recovery_body = load_frontmatter(raw_text)
    if not isinstance(frontmatter, dict):
        frontmatter = {}
    frontmatter_uuid = str(frontmatter.get("uuid") or "").strip()
    legacy_id = str(frontmatter.get("id") or "").strip()
    if frontmatter_uuid and legacy_id and frontmatter_uuid != legacy_id:
        return ArtifactIdentity(
            artifact_id=None,
            artifact_kind="human_note",
            note_path=safe_note_path,
            identity_source="frontmatter.uuid+frontmatter.id",
            identity_state="conflicting",
            owns_identity=False,
        )
    if frontmatter_uuid:
        return ArtifactIdentity(
            artifact_id=frontmatter_uuid,
            artifact_kind="human_note",
            note_path=safe_note_path,
            identity_source="frontmatter.uuid",
            identity_state="resolved",
        )

    if legacy_id:
        return ArtifactIdentity(
            artifact_id=legacy_id,
            artifact_kind="human_note",
            note_path=safe_note_path,
            identity_source="frontmatter.id",
            identity_state="legacy_resolved",
        )

    if _is_create_once(resolved_root, contained_artifact_path):
        if allow_recovered_identity:
            return _recovery_identity(
                artifact_path=contained_artifact_path,
                vault_root=resolved_root,
                safe_note_path=safe_note_path,
                body=recovery_body,
                frontmatter=frontmatter,
            )
        return _unresolved_identity(safe_note_path)

    return _unresolved_identity(safe_note_path)


def resolve_note_artifact_identity(
    *,
    artifact_path: Path,
    vault_root: Path,
    safe_note_path: str,
    body: str | None = None,
    heal_missing_uuid: bool = False,
    allow_recovered_identity: bool = False,
) -> ArtifactIdentity:
    """Resolve identity, with healing available only as an explicit opt-in.

    The default is the read-only inspection path. Recovered identity is never
    treated as permission to heal or grant a mutation; only an explicit
    ``heal_missing_uuid=True`` may invoke the guarded, version-checked repair.
    """
    identity = inspect_note_artifact_identity(
        artifact_path=artifact_path,
        vault_root=vault_root,
        safe_note_path=safe_note_path,
        body=body,
        allow_recovered_identity=allow_recovered_identity,
    )
    if (
        not heal_missing_uuid
        or identity.artifact_id is not None
        or identity.identity_state == "recovered"
        or not identity.owns_identity
        or identity.artifact_kind != "human_note"
    ):
        return identity

    resolved_root = Path(vault_root).expanduser().resolve()
    contained_artifact_path = _contained_artifact_path(resolved_root, safe_note_path)
    if _is_create_once(resolved_root, contained_artifact_path):
        # Retained/create-once sources are byte-owned and cannot be healed by
        # this compatibility resolver, even when an old caller opts in. The
        # explicit repair seam is reserved for authorized rewritten notes.
        return identity
    try:
        healed_uuid = ensure_note_uuid(contained_artifact_path, vault_root=resolved_root)
    except KnowledgeAtomicExchangeNotApplied:
        # This is the only write failure that can be downgraded: the atomic
        # exchange proved that the source was not changed. Other failures
        # remain fail-closed and propagate to the authorized caller.
        healed_uuid = ""
    if healed_uuid:
        return ArtifactIdentity(
            artifact_id=healed_uuid,
            artifact_kind="human_note",
            note_path=safe_note_path,
            identity_source="uuid_healing",
            identity_state="healed",
        )
    return _unresolved_identity(safe_note_path)


def _unresolved_identity(safe_note_path: str) -> ArtifactIdentity:
    return ArtifactIdentity(
        artifact_id=None,
        artifact_kind="human_note",
        note_path=safe_note_path,
        identity_source="missing",
        identity_state="unresolved_missing_uuid",
    )


def _is_create_once(vault_root: Path, artifact_path: Path) -> bool:
    relative = artifact_path.relative_to(vault_root).as_posix()
    try:
        sources_root_rel = get_vault_sources_dir_rel(vault_root)
    except Exception as exc:  # noqa: BLE001 - identity healing cannot guess zone authority
        raise KnowledgeWriteConflict(
            f"cannot classify artifact identity without the selected vault Sources root: {exc}"
        ) from exc
    return (
        classify_note_in_vault(
            relative,
            WriteOperation.WRITE,
            vault_root=vault_root,
            sources_root_rel=sources_root_rel,
        )
        is NoteClass.CREATE_ONCE
    )


def _recovery_identity(
    *,
    artifact_path: Path,
    vault_root: Path,
    safe_note_path: str,
    body: str,
    frontmatter: dict,
) -> ArtifactIdentity:
    return ArtifactIdentity(
        artifact_id=resolve_recovered_note_identity(
            artifact_path,
            vault_root=vault_root,
            frontmatter=frontmatter,
            body=body,
        ),
        artifact_kind="human_note",
        note_path=safe_note_path,
        identity_source="recovery_candidate",
        identity_state="recovered",
    )


def resolve_recovered_note_identity(
    artifact_path: Path,
    *,
    vault_root: Path,
    frontmatter: dict,
    body: str,
    companion_uuid: str | None = None,
    invalid_frontmatter: bool = False,
) -> str:
    """Return the shared, read-only identity candidate for a retained note.

    A content-matched companion is preferred so a UUID-less retained source
    preserves continuity with the prior ingest.  The path-derived candidate is
    only the fallback; neither branch writes the source or authorizes repair.
    ``companion_uuid`` lets the ingest compatibility seam pass its already
    inspected result without changing its test and caller contract.
    """
    resolved_root = Path(vault_root).expanduser().resolve()
    title = _frontmatter_title(frontmatter) or _derive_title(body, artifact_path)
    recovered_companion_uuid = (
        find_recovered_companion_uuid(
            resolved_root,
            hashlib.sha256(canonical_product_body_text(body).encode("utf-8")).hexdigest(),
            title,
        )
        if companion_uuid is None
        else str(companion_uuid).strip()
    )
    if recovered_companion_uuid:
        return recovered_companion_uuid
    relative = artifact_path.resolve().relative_to(resolved_root).as_posix()
    if invalid_frontmatter:
        return str(uuid.uuid5(VAULT_NOTE_UUID_NAMESPACE, f"invalid-frontmatter:{relative}"))
    return resolve_read_only_derived_uuid(artifact_path, vault_root=resolved_root)


def find_recovered_companion_uuid(vault_root: Path, text_sha256: str, title: str | None) -> str:
    """Find a canonical companion UUID by retained-body fingerprint and title."""
    if not text_sha256:
        return ""
    companions_dir = vault_root / Path(get_vault_system_dir_rel(vault_root)) / "companions"
    if not companions_dir.exists():
        return ""
    matches: list[str] = []
    for candidate in companions_dir.glob("*.md"):
        try:
            frontmatter, _ = load_frontmatter(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(frontmatter, dict) or frontmatter.get("content_hash") != text_sha256:
            continue
        note_uuid = str(frontmatter.get("uuid", "")).strip()
        if not note_uuid:
            continue
        if title:
            companion_title = _normalize_title(str(frontmatter.get("title", "")))
            if companion_title != _normalize_title(title):
                continue
        matches.append(note_uuid)
    return matches[0] if len(matches) == 1 else ""


def _normalize_title(value: str) -> str | None:
    cleaned = " ".join(value.split())
    return cleaned or None


def _coerce_to_str(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return _coerce_to_str(value[0])
    return None


def _frontmatter_title(frontmatter: dict) -> str | None:
    value = _coerce_to_str(frontmatter.get("title"))
    return _normalize_title(value) if value is not None else None


def _derive_title(body: str, path: Path) -> str:
    first_non_empty: str | None = None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if hashes == 1:
                candidate = _normalize_title(stripped[1:])
                if candidate:
                    return candidate
        if first_non_empty is None:
            first_non_empty = stripped
    if first_non_empty:
        candidate = _normalize_title(first_non_empty)
        if candidate:
            return candidate
    return _normalize_title(path.stem) or "Untitled"


def _contained_artifact_path(vault_root: Path, safe_note_path: str) -> Path:
    candidate = PurePosixPath(safe_note_path)
    if (
        not safe_note_path
        or candidate.is_absolute()
        or ".." in candidate.parts
        or candidate.as_posix() in {"", "."}
    ):
        raise ValueError(f"artifact path is outside vault root: {safe_note_path}")
    resolved_root = Path(vault_root).expanduser().resolve()
    resolved_path = (resolved_root / Path(*candidate.parts)).resolve()
    resolved_path.relative_to(resolved_root)
    return resolved_path


def _companion_identity(*, vault_root: Path, safe_note_path: str) -> ArtifactIdentity | None:
    candidate = PurePosixPath(safe_note_path)
    parts = candidate.parts
    if len(parts) < 3 or not parts[-1].endswith(".md"):
        return None

    parent = PurePosixPath(*parts[:-1]).as_posix()
    companion_dirs = {
        (Path(get_vault_system_dir_rel(vault_root)) / "companions").as_posix(),
        PurePosixPath("_system/companions").as_posix(),
    }
    if parent not in companion_dirs:
        return None

    note_uuid = Path(parts[-1]).stem.strip()
    if not note_uuid:
        return ArtifactIdentity(
            artifact_id=None,
            artifact_kind="companion_note",
            note_path=safe_note_path,
            identity_source="companion_path",
            identity_state="unresolved_missing_companion_uuid",
            owns_identity=False,
        )
    return ArtifactIdentity(
        artifact_id=f"companion:{note_uuid}",
        artifact_kind="companion_note",
        note_path=safe_note_path,
        identity_source="companion_path",
        identity_state="companion_of_resolved",
        companion_of=note_uuid,
        owns_identity=False,
    )


__all__ = [
    "ArtifactIdentity",
    "find_recovered_companion_uuid",
    "inspect_note_artifact_identity",
    "resolve_recovered_note_identity",
    "resolve_note_artifact_identity",
]
