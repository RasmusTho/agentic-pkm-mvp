from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from psycopg import IntegrityError

from app.domain.binding_ids import COMPATIBILITY_BINDING_ID
from app.db.db import conn_rw
from app.events.models import Event, new_event
from app.events.provenance import EventProvenance
from app.settings import settings
from app.db.store_backend_hint import resolved_store_backend_hint

logger = logging.getLogger(__name__)

_AUDIT_INSERT_SQL = """
INSERT INTO audit (
    id, vault_binding_id, object_id, agent, action, ts, trace_id, details
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
"""


def _audit_pg_backend_selected() -> bool:
    explicit_backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    if explicit_backend:
        return explicit_backend == "pg"
    settings_backend = str(getattr(settings, "store_backend", "") or "").strip().lower()
    if settings_backend == "pg":
        return True
    return resolved_store_backend_hint() == "pg"

def audit_event(
    *,
    event: str,
    object_id: str | None,
    agent: str,
    trace_id: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """
    Best-effort audit logger.
    Writes to audit table if DB is up, otherwise silently no-ops for pytest.
    """
    # Skip unless pg is explicit or already known from the store layer. Calling
    # the auto-detect resolver from this best-effort audit path can perform a
    # DNS/pg probe before the offline no-op below gets a chance to catch it.
    if not _audit_pg_backend_selected():
        return

    details = {
        "event": event,
        "extra": extra or {},
    }
    ts = datetime.now(timezone.utc)

    try:
        # Bound the connect on this best-effort path so an unreachable DB host
        # (e.g. memory/non-pg mode resolving a non-empty DSN to db:5432) cannot
        # stall in DNS/socket resolution before the offline except below catches.
        with conn_rw(connect_timeout=1) as conn:
            _insert_audit_row(
                conn,
                object_id=object_id,
                agent=agent,
                action=event,
                ts=ts,
                trace_id=trace_id,
                details=details,
            )
    except Exception as exc:
        logger.error(
            "audit_event INSERT failed — best-effort audit write dropped",
            exc_info=exc,
            extra={"event": event, "agent": agent, "trace_id": trace_id},
        )
        return


def _insert_audit_row(
    conn,
    *,
    object_id: str | None,
    agent: str,
    action: str,
    ts: datetime,
    trace_id: str,
    details: dict[str, Any],
) -> None:
    """Insert one audit row, falling back to a NULL object_id on FK violation.

    The ``audit.object_id`` FK references canonical ``store_objects`` after
    migration #3510. An audit emitted before its object's canonical upsert, or
    for a genuinely unknown id, still raises an FK ``IntegrityError`` and would
    otherwise drop the row entirely.

    To keep the audit trail honest without repointing/dropping the FK (DB audit
    is not the durable system-of-record — that is a separate Storage-lifecycle
    epic), retry once with ``object_id = NULL`` and preserve the original id in
    ``details["object_ref"]``. The first attempt runs inside a SAVEPOINT
    (``conn.transaction()``) so its failure does not poison the surrounding
    transaction before the retry.
    """
    if object_id is None:
        # No FK to satisfy — a single direct insert is enough.
        with conn.cursor() as cur:
            cur.execute(
                _AUDIT_INSERT_SQL,
                (
                    str(uuid.uuid4()),
                    COMPATIBILITY_BINDING_ID,
                    None,
                    agent,
                    action,
                    ts,
                    trace_id,
                    json.dumps(details),
                ),
            )
        return

    try:
        # SAVEPOINT-scoped first attempt: an FK violation here is rolled back to
        # the savepoint, leaving the connection usable for the NULL retry.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    _AUDIT_INSERT_SQL,
                    (
                        str(uuid.uuid4()),
                        COMPATIBILITY_BINDING_ID,
                        object_id,
                        agent,
                        action,
                        ts,
                        trace_id,
                        json.dumps(details),
                    ),
                )
        return
    except IntegrityError:
        # object_id is not present in the FK-referenced canonical store.
        # Preserve it in details and write with NULL FK.
        logger.warning(
            "audit object_id %s not in store_objects table (FK); writing row with NULL "
            "object_id and preserving the id in details.object_ref",
            object_id,
        )

    fallback_details = dict(details)
    fallback_details["object_ref"] = object_id
    with conn.cursor() as cur:
        cur.execute(
            _AUDIT_INSERT_SQL,
            (
                str(uuid.uuid4()),
                COMPATIBILITY_BINDING_ID,
                None,
                agent,
                action,
                ts,
                trace_id,
                json.dumps(fallback_details),
            ),
        )


class AuditEmitter(Protocol):
    """The existing audit fact boundary, independent of its persistence mechanism."""

    def __call__(
        self, *, object_id: str | None, agent: str, action: str,
        trace_id: str | None, details: dict | None = None,
    ) -> None: ...


_AUDIT_CACHE: list[str] = []
_AUDIT_CACHE_LIMIT = 1024
_AUDIT_LOCK = threading.Lock()


def _configured_event_provenance() -> EventProvenance | None:
    try:
        from app.settings.runtime import get_settings_bundle

        return EventProvenance.from_instance(get_settings_bundle().instance)
    except Exception:
        return None


def _serialize_event(event: Event) -> str:
    return event.model_dump_json()


def _append_cache(json_line: str) -> None:
    with _AUDIT_LOCK:
        _AUDIT_CACHE.append(json_line)
        overflow = len(_AUDIT_CACHE) - _AUDIT_CACHE_LIMIT
        if overflow > 0:
            del _AUDIT_CACHE[:overflow]


def _cache_and_maybe_persist(json_line: str) -> None:
    _append_cache(json_line)
    path = _audit_log_path()
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json_line)
        if not json_line.endswith("\n"):
            fh.write("\n")


def _audit_log_path() -> Path | None:
    raw = os.environ.get("AUDIT_LOG_PATH", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def audit_log(
    *,
    object_id: str | None,
    agent: str,
    action: str,
    trace_id: str | None,
    details: dict | None = None,
) -> None:
    event = new_event(
        event_type=action,
        payload={"object_id": object_id, "agent": agent, "details": details or {}},
        trace_id=trace_id,
        source=agent,
        event_provenance=_configured_event_provenance(),
    )
    json_line = _serialize_event(event)

    _cache_and_maybe_persist(json_line)
    try:
        audit_event(
            event=action,
            object_id=object_id,
            agent=agent,
            trace_id=trace_id or "",
            extra=details or {},
        )
    except Exception:
        # Best effort: fall back to cache/file only.
        return


def _audit_ring_snapshot() -> list[dict[str, Any]]:
    with _AUDIT_LOCK:
        return [json.loads(line) for line in _AUDIT_CACHE]
