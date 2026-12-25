from __future__ import annotations

import logging
from functools import partial
from typing import Any, Dict
from uuid import UUID

from app.components.embeddings import EmbeddingIdentity, get_embedding_identity
from app.components.llm.fabric import get_embeddings_client
from app.components.llm.router import LLMTaskIntent
from app.embedding_config import coerce_floats
from app.index.artifact_metadata import (
    build_indexed_unit_payload,
    canonicalize_indexable_text,
    canonicalize_indexed_text,
    extract_indexable_text,
)
from app.index.embedding_identity import (
    IndexEmbeddingIdentityMismatch,
    ensure_index_primary_identity,
)
from app.llm.embed_queue import EmbedDeadLetterError
from app.llm.fallback_orchestrator import embed_with_fallback
from app.llm.embeddings import EMBED_MODEL
from app.outbox import events as outbox_events
from app.objects import ObjectStore
from app.stores import get_vector_index

logger = logging.getLogger(__name__)
_NOT_PREPARED = object()


def _extract_object_id(evt: Dict[str, Any]) -> str | None:
    payload = evt.get("payload")
    if isinstance(payload, dict):
        obj_id = payload.get("object_id")
        if obj_id:
            return str(obj_id)
    obj_id = evt.get("object_id")
    return str(obj_id) if obj_id else None


def _extract_text(obj_payload: Dict[str, Any]) -> str:
    return canonicalize_indexable_text(obj_payload)


def _purge_vectors(idx: object, object_id: UUID, *, required: bool = False) -> int:
    purge = getattr(idx, "purge_vectors", None)
    if purge is None:
        if required:
            raise RuntimeError("vector index does not support required purge_vectors")
        return 0
    try:
        return purge(object_id, view=outbox_events.DEFAULT_EMBEDDING_VIEW)
    except Exception:
        if required:
            raise
        return 0


def _load_index_object(evt: Dict[str, Any]):
    object_id_raw = _extract_object_id(evt)
    if not object_id_raw:
        raise ValueError("index.embedding.requested missing payload.object_id")
    store = ObjectStore()
    try:
        return store.get_object(object_id_raw, strict_backend=True)
    except Exception as exc:
        raise RuntimeError(
            f"transient object-store lookup failure for embedding request: {object_id_raw}"
        ) from exc


def prepare_index_embedding(evt: Dict[str, Any], process):
    """Read the source before the worker admits an effect, then bind that snapshot."""
    return partial(process, prepared_object=_load_index_object(evt))


def process_event(evt: Dict[str, Any], *, prepared_object=_NOT_PREPARED) -> None:
    event_type = str(evt.get("event") or "").strip()

    # Legacy: embedding-in-event records (deprecated).
    if "embedding" in evt and "object_id" in evt:
        object_id = UUID(str(evt["object_id"]))
        kind = str(evt.get("kind") or "")
        source_ref = str(evt.get("source_ref") or "")
        raw_payload = dict(evt.get("payload") or {})
        payload = raw_payload.get("payload", raw_payload) if isinstance(raw_payload.get("payload"), dict) else raw_payload
        embedding = coerce_floats(evt.get("embedding") or [])
        model = str(evt.get("model") or EMBED_MODEL)
        identity = EmbeddingIdentity(provider="legacy-event", model=model, dim=len(embedding))

        idx = get_vector_index()
        raw_text = extract_indexable_text(payload)
        text = canonicalize_indexed_text(raw_text)
        # A precomputed legacy vector does not carry the bytes it embedded as
        # independently verifiable evidence.  Accept it only when the selected
        # payload text is already canonical byte-for-byte; otherwise fail
        # closed instead of stamping a canonical hash onto a raw-panel vector.
        if not text or text != raw_text:
            _purge_vectors(idx, object_id, required=True)
            return
        _purge_vectors(idx, object_id)
        payload = build_indexed_unit_payload(
            object_id=object_id,
            kind=kind,
            source_ref=source_ref,
            payload=payload,
            text=text,
            embedding_identity=identity,
        )
        idx.upsert(
            object_id=object_id,
            kind=kind,
            source_ref=source_ref,
            payload=payload,
            embedding=embedding,
            model=model,
            identity=identity,
        )
        outbox_events.emit_index_embedding_created(object_id=object_id, trace_id=str(evt.get("trace_id") or "") or None)
        return

    # Current: request event triggers embedding computation in the indexer.
    if event_type != outbox_events.INDEX_EMBEDDING_REQUESTED:
        return

    object_id_raw = _extract_object_id(evt)
    if not object_id_raw:
        raise ValueError("index.embedding.requested missing payload.object_id")

    obj = _load_index_object(evt) if prepared_object is _NOT_PREPARED else prepared_object
    if obj is None:
        trace_id = str(evt.get("trace_id") or "").strip() or None
        logger.warning(
            "index embedding request dropped (missing object) object_id=%s trace_id=%s",
            object_id_raw,
            trace_id or "-",
        )
        outbox_events.emit_index_embedding_failed(
            object_id=object_id_raw,
            trace_id=trace_id,
            error=f"missing object for embedding request: {object_id_raw}",
        )
        return

    obj_uuid = UUID(str(obj.uuid))
    obj_payload = dict(obj.payload or {})
    text = _extract_text(obj_payload)
    idx = get_vector_index()
    if not text:
        _purge_vectors(idx, obj_uuid, required=True)
        return

    embedder = get_embeddings_client(LLMTaskIntent(task_kind="embed", strict_identity_required=True))
    identity = get_embedding_identity(client=embedder)
    trace_id = str(evt.get("trace_id") or "").strip() or None

    actual_identity = identity
    is_fallback = False
    try:
        ensure_index_primary_identity(idx, identity)
        embedding, actual_identity, is_fallback = embed_with_fallback(
            text,
            primary_identity=identity,
            object_id=object_id_raw,
            primary_embed_callable=lambda: embedder.embed_text(text),
        )
    except EmbedDeadLetterError as exc:
        outbox_events.emit_index_embedding_failed(
            object_id=obj_uuid,
            trace_id=trace_id,
            source_ref=str(obj.source_ref or ""),
            provider=identity.provider,
            model=identity.model,
            expected_dim=identity.dim,
            error=str(exc),
        )
        return
    except IndexEmbeddingIdentityMismatch as exc:
        outbox_events.emit_index_embedding_failed(
            object_id=obj_uuid,
            trace_id=trace_id,
            source_ref=str(obj.source_ref or ""),
            provider=identity.provider,
            model=identity.model,
            expected_dim=identity.dim,
            error=str(exc),
        )
        return
    finally:
        close = getattr(embedder, "close", None)
        if callable(close):
            close()

    upsert_kwargs = {
        "kind": str(obj.kind or "note"),
        "source_ref": str(obj.source_ref or ""),
        "payload": build_indexed_unit_payload(
            object_id=obj_uuid,
            kind=str(obj.kind or "note"),
            source_ref=str(obj.source_ref or ""),
            payload=obj_payload,
            text=text,
            embedding_identity=actual_identity,
        ),
        "embedding": embedding,
        "model": actual_identity.model,
        "identity": actual_identity,
    }
    if is_fallback:
        upsert_kwargs["reconcilable_fallback"] = True
    idx.upsert(object_id=obj_uuid, **upsert_kwargs)

    outbox_events.emit_index_embedding_created(
        object_id=obj_uuid,
        trace_id=trace_id,
        provider=actual_identity.provider,
        model=actual_identity.model,
        dim=len(embedding),
        meta=(
            {
                "fallback_used": True,
                "primary_provider": identity.provider,
            }
            if is_fallback
            else None
        ),
    )


__all__ = ["process_event", "prepare_index_embedding"]
