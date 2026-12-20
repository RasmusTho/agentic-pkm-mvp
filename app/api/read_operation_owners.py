"""Composition of the AUTOOPS-03 read owners that live in the API layer.

``app.operations`` may not import ``app.api`` (import-linter interaction
contract), so the Companion vault-browser, relation-index and artifact-note
owners are bound here and handed to the dormant ``ReadOperationAdapter``.  This
module installs no route; it only names the production read owners.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from pathlib import PurePosixPath
import re

import yaml

from app.instance.context_bound_read import ContextBoundReadRoot
from app.instance.vault_registry import VaultRegistryStore
from app.knowledge.listing import KnowledgeNote, iter_note_files, list_notes
from app.knowledge.write_ops import read_note_text_with_version
from app.retrieval import capability as retrieval_capability
from app.operations.contracts import OperationItemOutcome
from app.operations.read_operations import (
    LIST_OPERATION_ID,
    READ_OPERATION_ID,
    READ_OWNERS,
    RELATED_OPERATION_ID,
    SEARCH_OPERATION_ID,
    ReadOperationAdapter,
    ReadOwner,
    ReadResult,
    bounded_limit,
    read_item,
    search_read_owner,
    source_freshness,
    target_identity,
)
from app.services.companion_note import is_companion_path
from app.text.helpers import extract_title, split_frontmatter


def build_read_operation_handlers() -> dict[str, ReadOwner]:
    """The production read owners admitted by AUTOOPS-03."""
    return {
        LIST_OPERATION_ID: _list_owner,
        READ_OPERATION_ID: read_owner,
        SEARCH_OPERATION_ID: search_read_owner(_retrieve_for_search),
        RELATED_OPERATION_ID: related_owner,
    }


def _retrieve_for_search(**kwargs):  # type: ignore[no-untyped-def]
    """Composition adapter from operation arguments to Retrieval's typed port."""

    return retrieval_capability.retrieve(retrieval_capability.RetrievalRequest(**kwargs))


def build_read_operation_adapter(registry_store: VaultRegistryStore) -> ReadOperationAdapter:
    """Explicit direct composition; never a runtime singleton."""
    return ReadOperationAdapter(registry_store=registry_store, owners=build_read_operation_handlers())


@dataclass(frozen=True)
class LocatedArtifact:
    root: ContextBoundReadRoot
    note: Mapping[str, object]
    notes: list[dict[str, object]]


@dataclass(frozen=True)
class RelationSignal:
    signal: str
    value: str
    weight: int
    provenance: str

    def to_dict(self) -> dict[str, object]:
        return {
            "signal": self.signal,
            "value": self.value,
            "weight": self.weight,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class RelatedNoteResult:
    note_path: str
    title: str
    artifact_uuid: str | None
    kind: str | None
    zone: str | None
    ranking_score: int
    ranking_signals: tuple[RelationSignal, ...]


@dataclass(frozen=True)
class _ListedItem:
    root_index: int
    root: ContextBoundReadRoot
    item: OperationItemOutcome


def collect_relation_notes(vault_root: Path) -> list[dict[str, object]]:
    """Collect owner-neutral relation inputs from one already-selected vault.

    This seam deliberately returns only source-owned note metadata. HTTP route
    models remain responsible for projecting it into browser response shapes.
    """

    notes: list[dict[str, object]] = []
    root = Path(vault_root)
    if not root.exists():
        return notes
    for candidate, note_path in iter_note_files(root):
        if not candidate.is_file():
            continue
        try:
            body = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        frontmatter, _ = split_frontmatter(body)
        values: dict[str, object] = {}
        if frontmatter is not None:
            try:
                parsed = yaml.safe_load(frontmatter) or {}
            except Exception:
                parsed = {}
            if isinstance(parsed, dict):
                values = parsed
        source_note_path = _resolved_relation_path(candidate, root)
        if source_note_path is None:
            continue
        owns_identity = not is_companion_path(candidate, root)
        artifact_uuid = _relation_string(values.get("uuid")) if owns_identity else None
        notes.append(
            {
                "note_path": note_path,
                "title": _relation_title(body, fallback=Path(note_path).stem),
                "artifact_uuid": artifact_uuid,
                "owns_identity": owns_identity,
                "source_note_path": source_note_path,
                "kind": _relation_string(values.get("kind")),
                "zone": _relation_string(values.get("zone")) or _relation_zone(note_path),
                "source_ref": _relation_string(values.get("source_ref")),
                "tags": _coerce_relation_tags(values.get("tags") or values.get("tag")),
                "wikilink_targets": _wikilink_targets(body),
            }
        )
    return notes


def resolve_human_uuid_scope(
    notes: list[dict[str, object]], *, artifact_uuid: str
) -> dict[str, object] | str:
    """Resolve one human-owned UUID without treating a path as identity."""

    matches = [note for note in notes if note.get("artifact_uuid") == artifact_uuid]
    if not matches:
        return "artifact_not_found"
    source_paths = {
        str(note.get("source_note_path") or note.get("note_path")) for note in matches
    }
    if len(source_paths) > 1:
        return "identity_conflict"
    return next(
        (note for note in matches if note.get("note_path") == note.get("source_note_path")),
        matches[0],
    )


def locate_identity(
    stable_id: str, roots: tuple[ContextBoundReadRoot, ...]
) -> LocatedArtifact | str:
    """Resolve a stable identity to exactly one owner-enumerated note."""

    found: list[LocatedArtifact] = []
    for root in roots:
        notes = collect_relation_notes(root.root)
        if not any(note.get("artifact_uuid") == stable_id for note in notes):
            continue
        note = resolve_human_uuid_scope(notes, artifact_uuid=stable_id)
        if isinstance(note, str):
            return note
        found.append(LocatedArtifact(root, note, notes))
    if not found:
        return "artifact_not_found"
    if len(found) > 1:
        return "identity_conflict"
    return found[0]


# Compatibility alias for existing same-module test seams. New consumers use
# the public owner entrypoint above.
_LocatedArtifact = LocatedArtifact


def _list_owner(request, context, roots, registry_store) -> ReadResult:  # type: ignore[no-untyped-def]
    limit = bounded_limit(request, 250, 1000)
    query = request.arguments.get("query", "")
    cursor = request.arguments.get("cursor")
    if limit is None or not isinstance(query, str) or (cursor is not None and not isinstance(cursor, str)):
        return ReadResult("invalid_arguments", warning="limit must be 1..1000 and query a string")
    multi_root = len(roots) > 1
    decoded_cursor = _decode_multi_root_cursor(cursor) if multi_root else None
    if decoded_cursor is not None:
        cursor_index, cursor_binding_id, cursor_path = decoded_cursor
        if (
            not 0 <= cursor_index < len(roots)
            or roots[cursor_index].vault_binding_id != cursor_binding_id
        ):
            decoded_cursor = None
    listed_items: list[_ListedItem] = []
    unreadable = 0
    total_notes = 0
    filtered_notes = 0
    has_next = False
    previous_cursor: str | None = None
    freshness = source_freshness(context)
    for root_index, root in enumerate(roots):
        include_page = True
        page_cursor = cursor
        if multi_root:
            page_limit = limit + 1
            if decoded_cursor is not None:
                cursor_index, _cursor_binding_id, cursor_path = decoded_cursor
                if root_index < cursor_index:
                    include_page = False
                    page_cursor = None
                elif root_index == cursor_index:
                    page_cursor = cursor_path
                else:
                    page_cursor = None
        else:
            page_limit = limit
        page = list_notes(root.root, query=query, limit=page_limit, cursor=page_cursor)
        unreadable += page.unreadable_notes
        total_notes += page.total_notes
        filtered_notes += page.filtered_notes
        has_next = has_next or page.has_next
        if previous_cursor is None and not multi_root:
            previous_cursor = page.previous_cursor
        if not include_page:
            continue
        for note in page.notes:
            # A companion retains its source UUID for continuity but never owns it.
            owns_identity = not is_companion_path(root.root / note.note_path, root.root)
            uuid_value, title, kind = _list_note_fields(note)
            listed_items.append(
                _ListedItem(
                    root_index,
                    root,
                    read_item(
                        uuid_value if owns_identity else None,
                        note.note_path,
                        context,
                        root.vault_binding_id,
                        owner=READ_OWNERS[LIST_OPERATION_ID],
                        freshness=freshness,
                        title=title,
                        kind=kind,
                    ),
                )
            )
    page_items = listed_items[:limit]
    if multi_root:
        has_next = len(listed_items) > limit
        previous_cursor = cursor if cursor else None
    items = [listed.item for listed in page_items]
    next_cursor = None
    if has_next and page_items:
        last = page_items[-1]
        locator = str(last.item.payload["current_locator"])
        next_cursor = (
            _encode_multi_root_cursor(last.root_index, last.root.vault_binding_id, locator)
            if multi_root
            else locator
        )
    listing = {
        "cursor": cursor,
        "next_cursor": next_cursor,
        "previous_cursor": previous_cursor,
        "page_size": limit,
        "returned_notes": len(items),
        "total_notes": total_notes,
        "total_filtered_notes": filtered_notes,
        "has_next": has_next,
        "has_previous": bool(cursor),
    }
    freshness = {**freshness, "listing": listing}
    if unreadable:
        return ReadResult("partial", tuple(items), freshness, f"{unreadable} note(s) could not be read")
    return ReadResult("succeeded", tuple(items), freshness)


def _encode_multi_root_cursor(root_index: int, binding_id: str, note_path: str) -> str:
    payload = json.dumps(
        {"binding_id": binding_id, "note_path": note_path, "root_index": root_index},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "mr1." + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_multi_root_cursor(cursor: str | None) -> tuple[int, str, str] | None:
    if not cursor or not cursor.startswith("mr1."):
        return None
    encoded = cursor[4:]
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    root_index = payload.get("root_index")
    binding_id = payload.get("binding_id")
    note_path = payload.get("note_path")
    if type(root_index) is not int or root_index < 0:
        return None
    if not isinstance(binding_id, str) or not binding_id:
        return None
    if not isinstance(note_path, str) or not note_path:
        return None
    return root_index, binding_id, note_path


def _list_note_fields(note: KnowledgeNote) -> tuple[str | None, str, str | None]:
    """Extract only list-item identity fields for the non-HTTP operation client."""

    frontmatter, _ = split_frontmatter(note.body)
    values: dict[str, object] = {}
    if frontmatter is not None:
        try:
            loaded = yaml.safe_load(frontmatter) or {}
        except Exception:
            loaded = {}
        if isinstance(loaded, dict):
            values = loaded
    uuid_value = _list_string(values.get("uuid"))
    title = _list_string(values.get("title")) or extract_title(
        note.body, fallback=note.note_path.rsplit("/", 1)[-1].removesuffix(".md")
    )
    return uuid_value, title, _list_string(values.get("kind"))


def _list_string(value: object) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _relation_string(value: object) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _relation_title(body: str, *, fallback: str) -> str:
    frontmatter, _ = split_frontmatter(body)
    if frontmatter is not None:
        try:
            parsed = yaml.safe_load(frontmatter) or {}
        except Exception:
            parsed = {}
        if isinstance(parsed, dict):
            title = _relation_string(parsed.get("title"))
            if title:
                return title
    return extract_title(body, fallback=fallback)


def _relation_zone(note_path: str) -> str:
    parts = PurePosixPath(note_path).parts
    return parts[0] if parts else "root"


def _resolved_relation_path(candidate: Path, vault_root: Path) -> str | None:
    try:
        return candidate.resolve().relative_to(vault_root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _normalize_relation_token(value: str) -> str:
    token = str(value or "").strip()
    if "|" in token:
        token = token.split("|", 1)[0]
    if "#" in token:
        token = token.split("#", 1)[0]
    token = token.strip()
    if token.endswith(".md"):
        token = token[:-3]
    return token.lower()


_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _wikilink_targets(body: str) -> set[str]:
    return {
        token
        for match in _WIKILINK_RE.finditer(body)
        if (token := _normalize_relation_token(match.group(1)))
    }


def _coerce_relation_tags(raw: object) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, list):
        values = raw
    elif isinstance(raw, tuple | set):
        values = list(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            values = [part.strip().strip('"').strip("'") for part in stripped[1:-1].split(",")]
        elif "," in stripped:
            values = [part.strip() for part in stripped.split(",")]
        else:
            values = [stripped]
    else:
        values = [raw]
    return {
        str(value).strip().lstrip("#").lower()
        for value in values
        if str(value).strip()
    }


def _relation_link_keys(note: Mapping[str, object]) -> set[str]:
    note_path = str(note.get("note_path") or "")
    title = str(note.get("title") or "")
    artifact_uuid = str(note.get("artifact_uuid") or "")
    path = PurePosixPath(note_path)
    candidates = {
        note_path,
        note_path.removesuffix(".md"),
        path.name,
        path.name.removesuffix(".md"),
        title,
        artifact_uuid,
    }
    return {
        _normalize_relation_token(value)
        for value in candidates
        if str(value).strip()
    }


def _relation_signal(signal: str, value: str, *, weight: int, provenance: str) -> RelationSignal:
    return RelationSignal(signal, value, weight, provenance)


def _related_signals(
    target: Mapping[str, object], candidate: Mapping[str, object]
) -> list[RelationSignal]:
    target_path = str(target.get("note_path") or "")
    candidate_path = str(candidate.get("note_path") or "")
    target_keys = _relation_link_keys(target)
    candidate_keys = _relation_link_keys(candidate)
    target_links = target.get("wikilink_targets") or set()
    candidate_links = candidate.get("wikilink_targets") or set()
    target_tags = target.get("tags") or set()
    candidate_tags = candidate.get("tags") or set()
    signals: list[RelationSignal] = []

    if isinstance(target_links, set) and target_links.intersection(candidate_keys):
        signals.append(_relation_signal(
            "wikilink_outlink", candidate_path, weight=100,
            provenance=f"{target_path} wikilinks to candidate",
        ))
    if isinstance(candidate_links, set) and candidate_links.intersection(target_keys):
        signals.append(_relation_signal(
            "wikilink_backlink", target_path, weight=100,
            provenance=f"{candidate_path} wikilinks to scope artifact",
        ))
    if isinstance(target_tags, set) and isinstance(candidate_tags, set):
        for tag in sorted(target_tags.intersection(candidate_tags)):
            signals.append(_relation_signal(
                "shared_tag", tag, weight=30, provenance="frontmatter.tags",
            ))
    target_source = str(target.get("source_ref") or "")
    candidate_source = str(candidate.get("source_ref") or "")
    target_uuid = str(target.get("artifact_uuid") or "")
    candidate_uuid = str(candidate.get("artifact_uuid") or "")
    if candidate_source and candidate_source in {target_path, target_uuid}:
        signals.append(_relation_signal(
            "source_ref_points_to_scope", candidate_source, weight=80,
            provenance=f"{candidate_path} frontmatter.source_ref",
        ))
    if target_source and target_source in {candidate_path, candidate_uuid}:
        signals.append(_relation_signal(
            "scope_source_ref_points_to_candidate", target_source, weight=80,
            provenance=f"{target_path} frontmatter.source_ref",
        ))
    if target_source and candidate_source and target_source == candidate_source:
        signals.append(_relation_signal(
            "shared_source_ref", target_source, weight=60,
            provenance="frontmatter.source_ref",
        ))
    target_zone = str(target.get("zone") or "")
    candidate_zone = str(candidate.get("zone") or "")
    if target_zone and candidate_zone and target_zone == candidate_zone:
        signals.append(_relation_signal(
            "shared_zone", target_zone, weight=10, provenance="frontmatter.zone/path zone",
        ))
    return signals


def rank_related_notes(
    target: Mapping[str, object],
    notes: list[dict[str, object]],
    *,
    limit: int,
) -> list[RelatedNoteResult]:
    """Rank read-only relations without importing an HTTP response model."""

    results: list[RelatedNoteResult] = []
    target_path = target.get("note_path")
    for candidate in notes:
        if candidate.get("note_path") == target_path:
            continue
        signals = _related_signals(target, candidate)
        if not signals:
            continue
        results.append(
            RelatedNoteResult(
                note_path=str(candidate.get("note_path") or ""),
                title=str(candidate.get("title") or ""),
                artifact_uuid=_relation_string(candidate.get("artifact_uuid")),
                kind=_relation_string(candidate.get("kind")),
                zone=_relation_string(candidate.get("zone")),
                ranking_score=sum(signal.weight for signal in signals),
                ranking_signals=tuple(signals),
            )
        )
    results.sort(key=lambda result: (-result.ranking_score, result.note_path))
    return results[:limit]


def resolve_note_path(note_path: str, vault_root: Path) -> Path:
    """Resolve an owner-enumerated relative path without importing an HTTP route."""

    root = vault_root.resolve()
    resolved = (root / note_path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise FileNotFoundError(note_path) from exc
    return resolved


def _resolve_note_path(note_path: str, vault_root: Path) -> Path:
    """Compatibility seam for existing same-module tests."""

    return resolve_note_path(note_path, vault_root)


def _rank_related_notes(*args, **kwargs):  # type: ignore[no-untyped-def]
    """Compatibility seam for existing same-module tests."""

    return rank_related_notes(*args, **kwargs)


def read_owner(request, context, roots, registry_store) -> ReadResult:  # type: ignore[no-untyped-def]
    stable_id = target_identity(request)
    if stable_id is None:
        return ReadResult("invalid_arguments", warning="exactly one target with artifact_id is required")
    located = locate_identity(stable_id, roots)
    if isinstance(located, str):
        return ReadResult(located)
    root = located.root
    locator = str(located.note["note_path"])
    try:
        resolved = _resolve_note_path(locator, root.root)
        body, version = read_note_text_with_version(resolved)
    except FileNotFoundError:
        return ReadResult("artifact_not_found")
    except (OSError, UnicodeDecodeError):
        return ReadResult("artifact_inaccessible")
    freshness = source_freshness(context)
    return ReadResult(
        "succeeded",
        (
            read_item(
                stable_id, locator, context, root.vault_binding_id,
                owner=READ_OWNERS[READ_OPERATION_ID], freshness=freshness, version=version,
                title=extract_title(body, fallback=resolved.stem), body=body,
            ),
        ),
        freshness,
    )


def related_owner(request, context, roots, registry_store) -> ReadResult:  # type: ignore[no-untyped-def]
    stable_id = target_identity(request)
    limit = bounded_limit(request, 10, 50)
    if stable_id is None or limit is None:
        return ReadResult("invalid_arguments", warning="one artifact_id target and limit 1..50 are required")
    located = locate_identity(stable_id, roots)
    if isinstance(located, str):
        return ReadResult(located)
    freshness = source_freshness(context)
    items = tuple(
        read_item(
            result.artifact_uuid, result.note_path, context, located.root.vault_binding_id,
            owner=READ_OWNERS[RELATED_OPERATION_ID], freshness=freshness, title=result.title,
            provenance={
                "ranking_score": result.ranking_score,
                "signals": [signal.to_dict() for signal in result.ranking_signals],
            },
        )
        for result in _rank_related_notes(dict(located.note), located.notes, limit=limit)
    )
    return ReadResult("succeeded", items, freshness)


# Compatibility names for same-module callers; new callers use public owners.
_read_owner = read_owner
_related_owner = related_owner
_locate_identity = locate_identity
read_artifact = read_owner


__all__ = [
    "LocatedArtifact",
    "RelatedNoteResult",
    "RelationSignal",
    "build_read_operation_adapter",
    "build_read_operation_handlers",
    "collect_relation_notes",
    "locate_identity",
    "rank_related_notes",
    "read_artifact",
    "read_owner",
    "related_owner",
    "resolve_human_uuid_scope",
    "resolve_note_path",
]
