from __future__ import annotations

import heapq
import re
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Generator, Iterable, Iterator

from scripts.yaml_roundtrip import load_frontmatter

from app.config.paths import VaultRootMisconfiguredError, resolve_optional_vault_root
from app.agent_memory.candidate import (
    ActivationPolicy,
    MemoryCandidate,
    MemoryType,
    ReviewState,
    validated_memory_scope_id,
)
from app.agent_memory.materialization import (
    default_materialization_receipts_path,
    DEFAULT_MEMORY_DIR,
)
from app.agent_memory.promotion import PromotedMemory
from app.receipts.outbox_sources import open_receipt_source_records
from app.receipts.promotion_receipts import (
    PromotionReceiptQuery,
    PromotionReceiptRow,
    iter_promotion_receipt_rows,
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "we",
    "with",
}


@dataclass(frozen=True)
class RecallCandidate:
    promoted: PromotedMemory
    score: float
    reason: str
    artifact_path: str | None = None
    receipt_id: str | None = None
    memory_scope_id: str | None = None
    applied_scope_id: str | None = None


class _MaterializedReceiptReadError(RuntimeError):
    """Receipt traversal failed; no partial recall projection is admissible."""


def read_promoted_memories(
    *,
    vault_root: str | Path | None = None,
    outbox_path: str | Path | None = None,
    records: Iterable[dict[str, Any]] | None = None,
    memory_dir: str = DEFAULT_MEMORY_DIR,
    active_vault_id: str | None = None,
) -> list[PromotedMemory]:
    """Read materialized promoted memories back into frozen promotion artifacts."""

    resolved_root = _resolve_vault_root(vault_root)
    if resolved_root is None or not resolved_root.exists() or not resolved_root.is_dir():
        return []

    rows = _materialized_rows(
        vault_root=resolved_root,
        outbox_path=_resolve_outbox_path(outbox_path),
        records=records,
    )
    memories: list[tuple[str, PromotedMemory]] = []
    try:
        with closing(rows):
            for row in rows:
                promoted = _promoted_from_row(
                    row,
                    vault_root=resolved_root,
                    memory_dir=memory_dir,
                    active_vault_id=active_vault_id,
                )
                if promoted is not None:
                    memories.append((row.timestamp, promoted))
    except _MaterializedReceiptReadError:
        return []
    memories.sort(key=lambda item: item[0])
    return [promoted for _, promoted in memories]


def retrieve_relevant_promoted(
    query: str,
    *,
    k: int = 3,
    vault_root: str | Path | None = None,
    outbox_path: str | Path | None = None,
    records: Iterable[dict[str, Any]] | None = None,
    memory_dir: str = DEFAULT_MEMORY_DIR,
    active_scope_id: str | None = None,
    active_vault_id: str | None = None,
) -> list[RecallCandidate]:
    """Return a scarce, relevance-ranked subset of scope-eligible promoted memories.

    A bound ASK admits only memories with the same persisted scope. Missing
    bindings fail closed when a scope is active; unbound calls preserve the
    default behavior and consider all promoted memories.
    """

    if k <= 0:
        return []
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    if active_scope_id is not None and active_vault_id is None:
        return []

    resolved_root = _resolve_vault_root(vault_root)
    if resolved_root is None or not resolved_root.exists() or not resolved_root.is_dir():
        return []

    rows = _materialized_rows(
        vault_root=resolved_root,
        outbox_path=_resolve_outbox_path(outbox_path),
        records=records,
    )
    def candidates() -> Iterator[tuple[str, int, RecallCandidate]]:
        for position, row in enumerate(rows):
            promoted_with_scope = _promoted_from_row_with_scope(
                row,
                vault_root=resolved_root,
                memory_dir=memory_dir,
                active_vault_id=active_vault_id,
            )
            if promoted_with_scope is None:
                continue
            promoted, memory_scope_id = promoted_with_scope
            if active_scope_id is not None and memory_scope_id != active_scope_id:
                continue
            score, reason = _score(promoted, query_tokens)
            if score <= 0:
                continue
            yield (
                row.timestamp, position,
                RecallCandidate(
                    promoted=promoted,
                    score=score,
                    reason=reason,
                    artifact_path=row.artifact_path,
                    receipt_id=row.receipt_id,
                    memory_scope_id=memory_scope_id,
                    applied_scope_id=active_scope_id,
                ),
            )

    try:
        with closing(rows):
            selected = heapq.nlargest(k, candidates(), key=cmp_to_key(_compare_recall_candidates))
    except _MaterializedReceiptReadError:
        return []
    return [candidate for _, _, candidate in selected]


def _compare_recall_candidates(
    left: tuple[str, int, RecallCandidate], right: tuple[str, int, RecallCandidate],
) -> int:
    """Existing descending relevance order, then stable chronological ties."""

    left_key = (left[2].score, left[2].promoted.decided_at, left[2].promoted.candidate.title)
    right_key = (right[2].score, right[2].promoted.decided_at, right[2].promoted.candidate.title)
    if left_key != right_key:
        return (left_key > right_key) - (left_key < right_key)
    # Previously rows were sorted by timestamp before the stable relevance
    # sort. Earlier timestamps/source positions must therefore win a tie.
    return (left[:2] < right[:2]) - (left[:2] > right[:2])


def _resolve_vault_root(vault_root: str | Path | None) -> Path | None:
    if vault_root is not None:
        return Path(vault_root).expanduser().resolve()
    try:
        resolved = resolve_optional_vault_root()
    except VaultRootMisconfiguredError:
        return None
    return resolved.expanduser().resolve() if resolved is not None else None


def _resolve_outbox_path(outbox_path: str | Path | None) -> Path:
    if outbox_path is not None:
        return Path(outbox_path).expanduser()
    return default_materialization_receipts_path()


def _materialized_rows(
    *,
    vault_root: Path,
    outbox_path: Path | None,
    records: Iterable[dict[str, Any]] | None,
) -> Generator[PromotionReceiptRow, None, None]:
    source = nullcontext(records) if records is not None else open_receipt_source_records(outbox_path=outbox_path)
    try:
        with source as source_records:
            if source_records is None:
                return
            yield from iter_promotion_receipt_rows(
                source_records,
                PromotionReceiptQuery(
                    transition_family="agent_memory_materialization",
                    target_maturity="semantic_memory",
                    outcome_status="applied",
                ),
                vault_root=vault_root,
            )
    except Exception as exc:
        raise _MaterializedReceiptReadError("materialized receipt traversal unavailable") from exc


def _promoted_from_row(
    row: PromotionReceiptRow,
    *,
    vault_root: Path,
    memory_dir: str,
    active_vault_id: str | None,
) -> PromotedMemory | None:
    promoted_with_scope = _promoted_from_row_with_scope(
        row,
        vault_root=vault_root,
        memory_dir=memory_dir,
        active_vault_id=active_vault_id,
    )
    return promoted_with_scope[0] if promoted_with_scope is not None else None


def _promoted_from_row_with_scope(
    row: PromotionReceiptRow,
    *,
    vault_root: Path,
    memory_dir: str,
    active_vault_id: str | None,
) -> tuple[PromotedMemory, str | None] | None:
    if not row.artifact_path:
        return None
    note_path = (vault_root / row.artifact_path).resolve()
    if not _is_relative_to(note_path, vault_root.resolve()) or not note_path.exists():
        return None
    try:
        raw = note_path.read_text(encoding="utf-8")
    except OSError:
        return None
    frontmatter, body = load_frontmatter(raw)
    if not _is_agent_promoted_memory(frontmatter, row=row, memory_dir=memory_dir):
        return None
    if active_vault_id is not None and row.vault_id != active_vault_id:
        return None
    note_candidate_id = _first_str(frontmatter.get("promoted_from_candidate_id"))
    basis_candidate_id = _first_str(row.basis.get("candidate_id"))
    linkage_candidate_id = _first_str(row.artifact_linkage.get("candidate_id"))
    linkage_artifact_uuid = _first_str(
        row.artifact_linkage.get("artifact_uuid"),
        row.artifact_linkage.get("note_uuid"),
    )
    linkage_artifact_path = _first_str(
        row.artifact_linkage.get("artifact_path"),
        row.artifact_linkage.get("note_path"),
    )
    note_artifact_uuid = _first_str(frontmatter.get("uuid"))
    if (
        note_candidate_id is None
        or basis_candidate_id != note_candidate_id
        or linkage_candidate_id != note_candidate_id
        or note_artifact_uuid is None
        or row.artifact_uuid != note_artifact_uuid
        or linkage_artifact_uuid != row.artifact_uuid
        or linkage_artifact_path != row.artifact_path
    ):
        return None
    note_scope_id = validated_memory_scope_id(frontmatter.get("scope_id"))
    receipt_scope_id = validated_memory_scope_id(row.basis.get("scope_id"))
    if note_scope_id != receipt_scope_id:
        return None
    title, content = _title_and_content(body, fallback=note_path.stem)
    candidate_id = note_candidate_id
    decided_at = _parse_datetime(
        _first_str(frontmatter.get("decided_at"), row.timestamp)
    )
    promoted_at = _parse_datetime(row.timestamp)
    source_refs = _string_list(frontmatter.get("source_refs"))
    candidate = MemoryCandidate(
        candidate_id=candidate_id,
        title=title,
        memory_type=MemoryType.SEMANTIC_MEMORY,
        artifact_type=_first_str(frontmatter.get("artifact_type")) or "semantic_memory",
        review_state=ReviewState.ACCEPTED,
        activation_policy=ActivationPolicy.EXPLICIT_OR_CONTEXTUAL,
        inferred=_inferred_posture(frontmatter=frontmatter, row=row),
        source_refs=source_refs,
        derived_from=_first_str(frontmatter.get("derived_from")),
        generated_by=_first_str(frontmatter.get("generated_by")),
        scope_id=note_scope_id,
        content=content,
        observed_at=decided_at,
    )
    return (
        PromotedMemory(
            promotion_id=row.receipt_id,
            outcome=ReviewState.ACCEPTED,
            candidate=candidate,
            decided_by=_first_str(frontmatter.get("decided_by"), row.authority.get("requested_by")) or "unknown",
            decided_at=decided_at,
            decision_notes=_first_str(frontmatter.get("decision_notes")),
            promoted_at=promoted_at,
        ),
        candidate.scope_id,
    )


def _is_agent_promoted_memory(
    frontmatter: dict[str, Any],
    *,
    row: PromotionReceiptRow,
    memory_dir: str,
) -> bool:
    if row.target_maturity != "semantic_memory":
        return False
    if row.outcome_status != "applied":
        return False
    artifact_type = _first_str(frontmatter.get("artifact_type"))
    if artifact_type and artifact_type != "semantic_memory":
        return False
    labels = set(_string_list(frontmatter.get("labels")))
    if frontmatter.get("agent_promoted") is True or "agent-promoted-memory" in labels:
        return True
    return bool(row.artifact_path and row.artifact_path.startswith(f"{memory_dir.rstrip('/')}/"))


def _title_and_content(body: str, *, fallback: str) -> tuple[str, str]:
    lines = body.lstrip().splitlines()
    if lines and lines[0].startswith("# "):
        title = lines[0][2:].strip() or fallback
        content = "\n".join(lines[1:]).strip()
        return title, content or title
    content = body.strip()
    return fallback, content or fallback


def _score(promoted: PromotedMemory, query_tokens: set[str]) -> tuple[float, str]:
    title_tokens = _tokens(promoted.candidate.title)
    content_tokens = _tokens(promoted.candidate.content or "")
    source_tokens = _tokens(" ".join(promoted.candidate.source_refs))
    title_matches = query_tokens & title_tokens
    content_matches = query_tokens & content_tokens
    source_matches = query_tokens & source_tokens
    score = float((len(title_matches) * 3) + (len(content_matches) * 2) + len(source_matches))
    reason_parts: list[str] = []
    if title_matches:
        reason_parts.append(f"title matched {', '.join(sorted(title_matches))}")
    if content_matches:
        reason_parts.append(f"content matched {', '.join(sorted(content_matches))}")
    if source_matches:
        reason_parts.append(f"source matched {', '.join(sorted(source_matches))}")
    return score, "; ".join(reason_parts) or "no lexical overlap"


def _tokens(value: str) -> set[str]:
    return {
        token
        for token in (match.group(0).lower() for match in _TOKEN_RE.finditer(value))
        if len(token) > 1 and token not in _STOPWORDS
    }


def _first_str(*values: object) -> str | None:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _string_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, tuple):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _inferred_posture(*, frontmatter: dict[str, Any], row: PromotionReceiptRow) -> bool:
    inferred = _bool_or_none(frontmatter.get("inferred"))
    if inferred is not None:
        return inferred
    inferred = _bool_or_none(row.basis.get("inferred"))
    if inferred is not None:
        return inferred
    return True


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1"}:
            return True
        if normalized in {"false", "no", "0"}:
            return False
    return None


def _parse_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


__all__ = [
    "RecallCandidate",
    "read_promoted_memories",
    "retrieve_relevant_promoted",
]
