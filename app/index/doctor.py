from __future__ import annotations

import os
from dataclasses import asdict
import threading
import time
from typing import Any, Dict
from uuid import UUID

from app.components.embeddings import EmbeddingIdentity
from app.components.llm.fabric import LLMTaskIntent, get_embeddings_client
from app.stores import get_vector_index

try:  # Runtime type hints without hard dependencies at import time
    from app.stores.memory import MemoryVectorIndex
except Exception:  # pragma: no cover - memory backend optional in some contexts
    MemoryVectorIndex = None  # type: ignore

_RECONCILE_HINT = "python -m app.cli index reconcile"


def inspect_source_projections(
    object_ids: tuple[UUID, ...], *, vault_binding_id: str
) -> dict[str, dict[str, Any]]:
    """Read selected committed object/vector/relation facts without repairing them.

    This is the diagnostic service boundary for consumers that need actual
    projection observations, rather than Store handles or the legacy contract
    shims. PostgreSQL reads use the selected binding on every provider. The
    explicitly configured memory backend keeps its existing process-local
    semantics. Missing projections remain missing; provider failures propagate.
    This query neither warms the retrieval cache nor invokes embedding/repair.
    """
    from app.index.artifact_metadata import canonicalize_indexable_text, compute_payload_content_hash
    from app.objects import resolve_object_store_port
    from app.stores import get_relation_index

    binding = resolve_object_store_port(vault_binding_id=vault_binding_id)
    vectors: Any
    links: Any
    if binding.backend == "pg":
        from app.stores.pg import PgRelationIndex, PgVectorIndex

        vectors = PgVectorIndex(vault_binding_id=vault_binding_id)
        links = PgRelationIndex(vault_binding_id=vault_binding_id)
    else:
        vectors, links = get_vector_index(), get_relation_index()
    requested = {str(object_id) for object_id in object_ids}
    vector_rows = {str(row["object_id"]): row for row in vectors.all_rows()
                   if str(row["object_id"]) in requested}
    result = {}
    for object_id in object_ids:
        obj = binding.store.get(object_id)
        payload = obj.get("payload", {}) if obj is not None else {}
        vector = vector_rows.get(str(object_id), {})
        memberships = links.memberships(object_id)
        result[str(object_id)] = {
            "object_text": canonicalize_indexable_text(payload),
            "store_content_hash": compute_payload_content_hash(payload) if obj is not None else None,
            "store_source_ref": obj.get("source_ref") if obj is not None else None,
            "index_content_hash": vector.get("payload", {}).get("provenance", {}).get("content_hash"),
            "index_source_ref": vector.get("source_ref"),
            "memberships": [asdict(row) | {"object_id": str(row.object_id)} for row in memberships],
            "neighbors": {kind: sorted(str(value) for value in links.neighbors(object_id, rel=kind, k=100))
                          for kind in ("supports", "extends", "contradicts", "derived_from")},
        }
    return result


def _load_pg_diagnostics() -> tuple[Any, Any, Any, Any, Any] | None:
    """Load the optional Postgres diagnostic adapter after this module initializes.

    ``app.stores.pg`` imports indexable-text helpers whose panel dependencies
    eventually import the health contract, and the health contract imports this
    module.  Eagerly importing the adapter here therefore turns a valid
    Postgres installation into a false ``PgVectorIndex = None`` result depending
    on import order.  Keep the optional boundary lazy so a completed doctor
    module is already available when that dependency chain returns to it.
    """
    try:
        from app.stores.pg import (
            PgVectorIndex,
            inspect_pg_content_hash_staleness,
            inspect_pg_identity_tuples,
            inspect_pg_index_state,
            inspect_pg_metadata_completeness,
        )
    except Exception:  # pragma: no cover - pg backend optional in some contexts
        return None
    return (
        PgVectorIndex,
        inspect_pg_content_hash_staleness,
        inspect_pg_identity_tuples,
        inspect_pg_index_state,
        inspect_pg_metadata_completeness,
    )


def _identity_tuple(entry: Dict[str, Any]) -> tuple:
    """Normalize a raw identity-tuple row into a comparable (provider, model, dim, normalize)."""
    return (
        entry.get("provider"),
        entry.get("model"),
        entry.get("dim"),
        entry.get("normalize"),
    )


def _identity_to_dict(identity: EmbeddingIdentity | None) -> Dict[str, Any] | None:
    if identity is None:
        return None
    return {
        "provider": identity.provider,
        "model": identity.model,
        "dim": identity.dim,
        "normalize": identity.normalize,
    }


def inspect_retrieval_index_divergence() -> Dict[str, Any]:
    """Compare the in-process hybrid retrieval cache against the durable vector index.

    KERNEL-05 (audit invariant I-D3): the hybrid store is a cache-through of
    ``store_vector_index`` and must never diverge from it. Read-only; never
    mutates either side. When the cache has not been warmed yet (empty), this
    reports zero divergence rather than a false positive — an unwarmed cache
    is expected on a cold process, not a fault.
    """
    from app.retrieval.hybrid import get_store

    vector_index = get_vector_index()
    try:
        durable_ids = {str(row["object_id"]) for row in vector_index.all_rows()}
    except Exception:
        return {"checked": False, "reason": "durable index unavailable", "missing_from_cache": 0, "extra_in_cache": 0}

    cache_docs = get_store().all()
    if not cache_docs:
        return {"checked": True, "cache_warmed": False, "missing_from_cache": 0, "extra_in_cache": 0}

    cache_ids = {doc.doc_id for doc in cache_docs}
    missing_from_cache = sorted(durable_ids - cache_ids)
    extra_in_cache = sorted(cache_ids - durable_ids)
    return {
        "checked": True,
        "cache_warmed": True,
        "missing_from_cache": len(missing_from_cache),
        "missing_from_cache_sample": missing_from_cache[:5],
        "extra_in_cache": len(extra_in_cache),
        "extra_in_cache_sample": extra_in_cache[:5],
    }


_DIAGNOSE_TTL_S = float(os.getenv("INDEX_DOCTOR_TTL_S", "10"))
_diagnose_cache: tuple[float, Dict[str, Any]] | None = None
_diagnose_lock = threading.Lock()


def _cached_diagnose() -> Dict[str, Any] | None:
    global _diagnose_cache
    cache = _diagnose_cache
    if cache is None:
        return None
    ts, value = cache
    if (time.monotonic() - ts) > _DIAGNOSE_TTL_S:
        return None
    return value


def diagnose_index(*, use_cache: bool = False, include_vault_coverage: bool = False) -> Dict[str, Any]:
    """Return embedding-index diagnostics.

    The status-request path passes ``use_cache=True`` to bound diagnostic
    work to one DB inspection per ``INDEX_DOCTOR_TTL_S`` seconds (default
    10s). Other callers default to fresh evaluation so changes in identity
    configuration are immediately visible.

    ``include_vault_coverage`` additionally scans the bound vault for markdown
    notes with no corresponding ``store_objects`` row (#2324 coverage gap).
    It is opt-in and off by default because it performs a filesystem walk of
    the vault, which is more expensive than the DB-only checks and requires a
    bound ``VAULT_ROOT``; the CLI ``--coverage`` flag and ``make verify``-style
    callers opt in explicitly. This diagnosis path is always read-only: it
    never re-embeds or backfills. Repair is the operator's explicit,
    opt-in job (``index rebuild`` for individual objects); #2297's
    ``index reconcile`` remains the identity-convergence tool and is untouched
    by this coverage/completeness path.
    """
    global _diagnose_cache
    if use_cache:
        cached = _cached_diagnose()
        if cached is not None:
            return cached
    client = get_embeddings_client(LLMTaskIntent(task_kind="embed", determinism_required=False))
    expected_identity = client.identity
    vector_index = get_vector_index()
    stored_identity = None
    if hasattr(vector_index, "get_identity"):
        try:
            stored_identity = vector_index.get_identity()  # type: ignore[attr-defined]
        except Exception:
            stored_identity = None

    backend = vector_index.__class__.__name__
    issues: list[str] = []
    warnings: list[str] = []
    empty_index = False
    mixed_identities: list[tuple] = []
    mixed_identity_count = 0
    metadata_completeness: Dict[str, Any] | None = None
    content_hash_staleness: Dict[str, Any] | None = None
    unembedded_object_count: int | None = None
    unembedded_issue_added = False

    if stored_identity is None:
        warnings.append("VectorIndex has no recorded embedding identity (empty index or legacy backend).")
    else:
        for field in ("provider", "model", "dim", "normalize"):
            expected_val = getattr(expected_identity, field)
            stored_val = getattr(stored_identity, field)
            if expected_val != stored_val:
                issues.append(f"Identity mismatch for {field}: expected {expected_val}, stored {stored_val}.")

    pg_state: dict[str, Any] | None = None
    pg_diagnostics = _load_pg_diagnostics()
    if pg_diagnostics is not None:
        (
            pg_vector_index_type,
            inspect_pg_content_hash_staleness,
            inspect_pg_identity_tuples,
            inspect_pg_index_state,
            inspect_pg_metadata_completeness,
        ) = pg_diagnostics
    else:
        pg_vector_index_type = None
        inspect_pg_content_hash_staleness = None
        inspect_pg_identity_tuples = None
        inspect_pg_index_state = None
        inspect_pg_metadata_completeness = None
    if pg_vector_index_type is not None and isinstance(vector_index, pg_vector_index_type):
        if inspect_pg_index_state is not None:
            pg_state = inspect_pg_index_state()
            assert pg_state is not None
            empty_index = int(pg_state.get("rows") or 0) == 0
            if not pg_state.get("identity_present"):
                if empty_index:
                    warnings.append("Vector index is empty; no stored embedding identity recorded yet.")
                else:
                    issues.append("vector_index_meta is missing; embeddings must be rebuilt.")
            dims = pg_state.get("dims") or []
            distinct_dims = sorted({d for d in dims if isinstance(d, int)})
            if len(distinct_dims) > 1:
                issues.append(f"Mixed embedding dimensions present in Postgres index: {distinct_dims}.")
            wrong_rows = pg_state.get("rows_wrong_dim")
            if isinstance(wrong_rows, int) and wrong_rows > 0:
                issues.append(f"{wrong_rows} rows have embeddings not matching the recorded dimension.")
            unembedded_count, unembedded_samples = inspect_unembedded_pg_objects()
            unembedded_object_count = unembedded_count
            if unembedded_count:
                sample_text = ", ".join(unembedded_samples)
                if unembedded_count > len(unembedded_samples):
                    sample_text = f"{sample_text}, ..." if sample_text else "..."
                issues.append(
                    f"{unembedded_count} store_objects rows have no embedded "
                    f"store_vector_index row: {sample_text}"
                )
                unembedded_issue_added = True
            # Mixed-identity detection (CTI-1). Key on the full
            # (provider, model, dim, normalize) tuple, not provider alone: a
            # same-provider model swap at the same dim is still a semantically
            # mixed index (cosine across models is meaningless) and must be
            # reconciled. Reconcile — not a destructive full rebuild — is the
            # recommended repair, so rebuild_reason points at it below.
            if inspect_pg_identity_tuples is not None and not empty_index:
                identity_tuples = inspect_pg_identity_tuples()
                distinct = [_identity_tuple(entry) for entry in identity_tuples]
                if len(distinct) > 1:
                    mixed_identities = distinct
                    issues.append(
                        "Mixed embedding identities in index: "
                        f"{distinct}. Run '{_RECONCILE_HINT}' to converge."
                    )
                # ADR-0059 step 3 (#3406): row count diverging from the active primary
                # identity — a reconcile signal, distinct from "is the index mixed at
                # all" above. Keys on (provider, model) only, matching the comparison
                # rebuild_from_durable_index() makes against get_embedding_identity().
                # Content-free: counts and identity tuples only, no row/note content.
                mixed_identity_count = sum(
                    int(entry.get("count") or 0)
                    for entry in identity_tuples
                    if (entry.get("provider"), entry.get("model"))
                    != (expected_identity.provider, expected_identity.model)
                )
            # Metadata/provenance completeness (#2324). Distinct from identity drift/mixed-
            # identity above: a row can carry one consistent identity and still be missing
            # language/provenance/embedding-identity-stamp fields required by the
            # W3-SPINE-01 retrieved-unit payload contract (docs/DB_SCHEMA.md ::
            # store_vector_index). This is read-only diagnosis only; no repair here.
            if inspect_pg_metadata_completeness is not None and not empty_index:
                completeness = inspect_pg_metadata_completeness()
                if completeness.get("missing_count"):
                    metadata_completeness = completeness
                    sample_text = ", ".join(completeness.get("missing_sample_ids") or [])
                    if completeness["missing_count"] > len(completeness.get("missing_sample_ids") or []):
                        sample_text = f"{sample_text}, ..." if sample_text else "..."
                    warnings.append(
                        f"{completeness['missing_count']} store_vector_index rows are missing "
                        f"language/provenance/embedding-identity metadata: {sample_text}"
                    )
            # Content-hash staleness (KERNEL-06, #2768, I-D1): read-only re-embed
            # candidate listing. Never mutates; `index reconcile` is the explicit
            # repair (cross-task invariant #5).
            if inspect_pg_content_hash_staleness is not None and not empty_index:
                staleness = inspect_pg_content_hash_staleness()
                if staleness.get("stale_count"):
                    content_hash_staleness = staleness
                    sample_text = ", ".join(staleness.get("stale_sample_ids") or [])
                    if staleness["stale_count"] > len(staleness.get("stale_sample_ids") or []):
                        sample_text = f"{sample_text}, ..." if sample_text else "..."
                    warnings.append(
                        f"{staleness['stale_count']} store_vector_index rows have stale "
                        f"content_hash (re-embed candidates): {sample_text}. "
                        f"Run '{_RECONCILE_HINT}' to re-embed."
                    )

    vault_coverage: Dict[str, Any] | None = None
    if include_vault_coverage:
        vault_coverage = inspect_vault_coverage_gap()
        if vault_coverage.get("error"):
            warnings.append(f"Vault coverage scan skipped: {vault_coverage['error']}")
        elif vault_coverage.get("missing_count"):
            sample_text = ", ".join(vault_coverage.get("missing_sample_paths") or [])
            if vault_coverage["missing_count"] > len(vault_coverage.get("missing_sample_paths") or []):
                sample_text = f"{sample_text}, ..." if sample_text else "..."
            warnings.append(
                f"{vault_coverage['missing_count']} vault notes have no store_objects row: {sample_text}"
            )

    retrieval_index_divergence = inspect_retrieval_index_divergence()
    if retrieval_index_divergence.get("checked") and retrieval_index_divergence.get("cache_warmed"):
        missing = retrieval_index_divergence.get("missing_from_cache") or 0
        extra = retrieval_index_divergence.get("extra_in_cache") or 0
        if missing or extra:
            warnings.append(
                "Retrieval cache diverges from the durable index: "
                f"{missing} rows missing from cache, {extra} extra rows in cache. "
                "Run rebuild_from_durable_index() to resync."
            )

    status = "ok"
    if issues:
        status = "error"
    elif warnings:
        status = "warn"

    compatible_identity: bool | None
    if stored_identity is None:
        compatible_identity = None if (empty_index or pg_state is None) else False
    else:
        compatible_identity = not bool(issues)

    rebuild_required = bool(issues)
    rebuild_reason = issues[0] if issues else None
    # When the index is mixed-identity, reconcile (not a destructive full rebuild)
    # is the correct repair — surface that as the primary rebuild_reason so callers
    # route to `index reconcile` rather than clearing and re-embedding everything.
    if mixed_identities:
        rebuild_reason = (
            f"Mixed embedding identities in index: {mixed_identities}. "
            f"Run '{_RECONCILE_HINT}' to converge."
        )

    result: Dict[str, Any] = {
        "timestamp": time.time(),
        "backend": backend,
        "expected_identity": _identity_to_dict(expected_identity),
        "stored_identity": _identity_to_dict(stored_identity),
        "stored_identity_present": stored_identity is not None,
        "compatible_identity": compatible_identity,
        "empty_index": empty_index,
        "rebuild_required": rebuild_required,
        "rebuild_reason": rebuild_reason,
        "issues": issues,
        "warnings": warnings,
        "status": status,
        "pg_state": pg_state,
        "mixed_identities": mixed_identities,
        "mixed_identity_count": mixed_identity_count,
        "unembedded_object_count": unembedded_object_count,
        "non_vector_issue_count": len(issues) - int(unembedded_issue_added),
        "metadata_completeness": metadata_completeness,
        "content_hash_staleness": content_hash_staleness,
        "vault_coverage": vault_coverage,
        "retrieval_index_divergence": retrieval_index_divergence,
    }
    with _diagnose_lock:
        _diagnose_cache = (time.monotonic(), result)
    return result


def reset_diagnose_cache() -> None:
    """Drop any cached diagnose_index result. Intended for tests."""
    global _diagnose_cache
    with _diagnose_lock:
        _diagnose_cache = None


class IndexDriftError(AssertionError):
    """Raised when durable objects exist with no embedded vector-index row.

    This is the #2252-class stall: a ``store_objects`` row is present but the
    outbox never drained, so no ``store_vector_index`` row with a non-empty
    embedding was written. The condition must fail loud rather than pass
    silently.
    """


def inspect_unembedded_pg_objects(*, limit: int = 5) -> tuple[int, list[str]]:
    """Return count and sample object ids present in ``store_objects`` but unembedded."""
    try:
        from app.stores.pg import _connect  # local import: pg backend is optional
    except Exception:  # pragma: no cover - pg backend optional in some contexts
        return 0, []

    from app.instance.binding_ids import COMPATIBILITY_BINDING_ID

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.object_id AS object_id, o.payload AS payload
                FROM store_objects AS o
                LEFT JOIN store_vector_index AS v
                  ON v.vault_binding_id = o.vault_binding_id
                 AND v.object_id = o.object_id
                 AND v.embedding IS NOT NULL
                 AND array_length(v.embedding, 1) > 0
                WHERE o.vault_binding_id = %s
                  AND v.object_id IS NULL
                  AND (
                    COALESCE(o.payload->>'content', '') <> ''
                    OR COALESCE(o.payload->>'text', '') <> ''
                    OR COALESCE(o.payload->>'raw_text', '') <> ''
                  )
                ORDER BY o.updated_at DESC
                """,
                (COMPATIBILITY_BINDING_ID,),
            )
            rows = cur.fetchall()

    from app.index.artifact_metadata import canonicalize_indexable_text

    indexable_rows = [
        row
        for row in rows
        if canonicalize_indexable_text(
            dict((row.get("payload") or {}) if isinstance(row, dict) else (row[1] or {}))
        )
    ]
    return len(indexable_rows), [
        str(row.get("object_id") if isinstance(row, dict) else row[0])
        for row in indexable_rows[:limit]
    ]


def inspect_vault_coverage_gap(*, limit: int = 5) -> Dict[str, Any]:
    """Return count and sample paths of vault markdown notes absent from ``store_objects``.

    Coverage-gap detection (#2324): correlates the bound vault's markdown files against
    ``store_objects`` by ``source_ref`` (the absolute file path ingest writes as
    ``source_ref``, see ``app/ingest/vault_alpha.py``/``app/ingest/vault_root.py``). This
    is distinct from ``inspect_unembedded_pg_objects``, which checks the next stage of the
    same pipeline (``store_objects`` row present but never embedded into
    ``store_vector_index``). Together the two checks span the full
    vault -> store_objects -> store_vector_index pipeline this issue owns.

    Read-only: this never ingests or writes. Returns ``{"error": <reason>}`` when no vault
    is bound or the Postgres backend is unavailable, so callers can treat the scan as
    best-effort rather than failing the whole diagnosis.
    """
    try:
        from app.config.paths import resolve_optional_vault_root
        from app.vault.companion_paths import is_companion_path
        from app.vault.manager import iter_vault_markdown_files
    except Exception as exc:  # pragma: no cover - defensive import guard
        return {"error": f"vault modules unavailable ({exc})"}

    try:
        vault_root = resolve_optional_vault_root()
    except Exception as exc:
        return {"error": f"failed to resolve vault root ({exc})"}
    if vault_root is None:
        return {"error": "no vault bound"}

    try:
        # Companion notes are never ingested, so their absence is not a gap.
        vault_paths = {
            str(p) for p in iter_vault_markdown_files(vault_root) if not is_companion_path(p, vault_root)
        }
    except Exception as exc:
        return {"error": f"vault scan failed ({exc})"}

    if not vault_paths:
        return {"checked": 0, "missing_count": 0, "missing_sample_paths": []}

    try:
        from app.stores.pg import _connect  # local import: pg backend is optional
    except Exception:  # pragma: no cover - pg backend optional in some contexts
        return {"error": "Postgres backend not available"}

    from app.instance.binding_ids import COMPATIBILITY_BINDING_ID

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT source_ref FROM store_objects "
                "WHERE vault_binding_id = %s AND source_ref IS NOT NULL",
                (COMPATIBILITY_BINDING_ID,),
            )
            indexed_refs = {str(row.get("source_ref") if isinstance(row, dict) else row[0]) for row in cur.fetchall()}

    missing = sorted(vault_paths - indexed_refs)
    return {
        "checked": len(vault_paths),
        "missing_count": len(missing),
        "missing_sample_paths": missing[:limit],
    }


def verify_object_embedded(object_id: str) -> None:
    """Fail loud when ``object_id`` is present in ``store_objects`` but unembedded.

    Drives the durable Postgres backend (the same ``store_vector_index`` table the
    consumer writes and recall reads). Raises :class:`IndexDriftError` when the
    object has no ``store_vector_index`` row carrying a non-empty embedding.

    This is the production verification entrypoint for the objects-present /
    no-vector drift the worker stall produces; ``make verify`` style drift checks
    and the indexer regression tests call it rather than re-implementing the
    assertion inline.
    """
    try:
        from app.stores.pg import _connect  # local import: pg backend is optional
    except Exception as exc:  # pragma: no cover - pg backend optional in some contexts
        raise RuntimeError("Postgres backend is required to verify embedding drift.") from exc

    from app.instance.binding_ids import COMPATIBILITY_BINDING_ID

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM store_objects "
                "WHERE vault_binding_id = %s AND object_id = %s LIMIT 1",
                (COMPATIBILITY_BINDING_ID, object_id),
            )
            if cur.fetchone() is None:
                return
            cur.execute(
                "SELECT 1 FROM store_vector_index "
                "WHERE vault_binding_id = %s AND object_id = %s "
                "AND embedding IS NOT NULL AND array_length(embedding, 1) > 0 "
                "LIMIT 1",
                (COMPATIBILITY_BINDING_ID, object_id),
            )
            embedded = cur.fetchone() is not None

    if not embedded:
        raise IndexDriftError(
            f"object {object_id} present in store_objects but has no embedded "
            "store_vector_index row (processed_total=0; #2252-class stall)"
        )


__all__ = [
    "diagnose_index",
    "reset_diagnose_cache",
    "inspect_unembedded_pg_objects",
    "inspect_vault_coverage_gap",
    "inspect_retrieval_index_divergence",
    "verify_object_embedded",
    "IndexDriftError",
]
