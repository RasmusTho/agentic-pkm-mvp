"""Knowledge-owned artifact identity inspection and explicit UUID healing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.knowledge.errors import KnowledgeAtomicExchangeNotApplied, KnowledgeWriteConflict
from app.knowledge.multiwriter import NoteClass, WriteOperation, classify_note_in_vault
from app.knowledge.note_uuid import ensure_note_uuid, resolve_read_only_derived_uuid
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
    frontmatter = _frontmatter(
        body if body is not None else contained_artifact_path.read_text(encoding="utf-8")
    )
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
                body=body,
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
    body: str | None,
) -> ArtifactIdentity:
    return ArtifactIdentity(
        artifact_id=resolve_read_only_derived_uuid(
            artifact_path,
            vault_root=vault_root,
        ),
        artifact_kind="human_note",
        note_path=safe_note_path,
        identity_source="recovery_candidate",
        identity_state="recovered",
    )


def _frontmatter(markdown: str) -> dict:
    frontmatter, _ = load_frontmatter(markdown)
    return frontmatter if isinstance(frontmatter, dict) else {}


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
    "inspect_note_artifact_identity",
    "resolve_note_artifact_identity",
]
