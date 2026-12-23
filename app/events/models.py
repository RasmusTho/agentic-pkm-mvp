from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.events.provenance import EventProvenance


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_event_id() -> str:
    return uuid4().hex


def new_trace_id() -> str:
    return uuid4().hex


class Event(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    event_type: str = Field(alias="event_type")
    event_id: str = Field(default_factory=new_event_id)
    trace_id: str | None = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    context_dimensions: Dict[str, Any] | None = None
    created_at: str = Field(default_factory=_now_iso)
    source: str | None = None
    instance_id: str = "home"
    # Non-semantic metadata, e.g. the KERNEL-08 (#2770) event-topic schema-registry
    # tag `{"payload_schema": "<topic>.v1"}`. Optional and absent by default so
    # existing DB-outbox rows (no meta at all) stay valid; absence at dispatch
    # time is the grandfathering signal (schema_version "v0", log-only).
    meta: Dict[str, Any] | None = None


def new_event(
    *,
    event_type: str,
    payload: Dict[str, Any] | None = None,
    context_dimensions: Dict[str, Any] | None = None,
    trace_id: str | None = None,
    source: str | None = None,
    event_id: str | None = None,
    created_at: str | None = None,
    instance_id: str | None = None,
    meta: Dict[str, Any] | None = None,
    event_provenance: EventProvenance | None = None,
) -> Event:
    data = dict(payload or {})
    event_kwargs: Dict[str, Any] = dict(
        event_type=event_type,
        event_id=event_id or new_event_id(),
        trace_id=trace_id,
        payload=data,
        context_dimensions=context_dimensions,
        created_at=created_at or _now_iso(),
        source=source,
        meta=meta,
    )
    if instance_id is not None:
        event_kwargs["instance_id"] = instance_id
    elif event_provenance is not None:
        event_kwargs["instance_id"] = event_provenance.instance_id
    return Event(**event_kwargs)


__all__ = ["Event", "new_event", "new_event_id", "new_trace_id"]
