from __future__ import annotations

from pathlib import Path
from typing import Any, Dict
from uuid import UUID

from app.events.schema import make_outbox_event
from app.events.provenance import EventProvenance
from app.outbox.diagnostics import INDEX_OUTBOX_PATH, append_jsonl_record


def _configured_event_provenance() -> EventProvenance | None:
    try:
        from app.settings.runtime import get_settings_bundle

        return EventProvenance.from_instance(get_settings_bundle().instance)
    except Exception:
        return None


def emit_index_object_embedded_with_vector(event: Dict[str, Any]) -> None:
    """LEGACY: emits index.object.embedded with an embedding vector.

    Kept only for historical replay/debugging; do not use for new code.
    New outbox records must not carry embedding vectors.
    """

    required = {"object_id", "kind", "source_ref", "payload", "embedding", "model"}
    missing = sorted(required - set(event.keys()))
    if missing:
        raise ValueError(f"index.object.embedded missing fields: {', '.join(missing)}")

    payload = dict(event)
    obj_id = payload["object_id"]
    payload["object_id"] = str(obj_id) if not isinstance(obj_id, UUID) else str(obj_id)
    payload.setdefault("topic", "index.object.embedded")

    trace_val = payload.get("trace_id") or payload.get("payload", {}).get("trace_id")
    envelope = make_outbox_event(
        "index.object.embedded",
        source=str(payload.get("source") or "indexer"),
        trace_id=str(trace_val) if trace_val else None,
        payload=payload,
        event_provenance=_configured_event_provenance(),
    )

    record = dict(payload)
    record.update(envelope.model_dump())
    append_jsonl_record(Path(INDEX_OUTBOX_PATH), record, require_event_id=True)


__all__ = ["emit_index_object_embedded_with_vector", "INDEX_OUTBOX_PATH"]
