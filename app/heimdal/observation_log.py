"""Heimdal observation log: the append-only Heimdal <-> Mimer seam (#3039).

Slice A2 of Epic #3019 (Heimdal v1). Ratified by ADR-0049 §1 (Heimdal owns
watch -> fetch -> transcribe -> attribute -> published event; Mimer owns
cognition from the handoff) and specified by
``docs/HEIMDAL/FABLE_COMPANION.md`` §4.2 (Heimdal-owned append-only log +
per-consumer cursors, DB-native, outbox-disciplined) and §1.2 (envelope
reuse; ``timestamp`` = emission time only).

Contract (HEIM-1, append-only truth):

- The log is insert-only. There is no update or delete API at any layer —
  the Python store exposes only :func:`append`, and the Postgres backend
  additionally enforces the invariant with a trigger that rejects UPDATE/
  DELETE at the database level (defense in depth: even a hand-written SQL
  statement against the table cannot rewrite history).
- Corrections and revisions are new rows. This module does not special-case
  them; a caller publishing a correction/revision simply appends another
  event whose payload carries ``supersedes``/``revision_of`` (FABLE_COMPANION
  §1.3/§3.5) -- the log itself has no opinion on payload shape (out of
  scope: event payload schema, that is A4 / §11#3).

This module does **not** fork or alter the existing DB outbox
(`app/services/outbox.py`) -- it reuses that module's envelope
(`OutboxEvent`/`make_outbox_event`) and idempotency-key discipline
(`derive_idempotency_key`) verbatim, generalizing the *pattern* to a
canonical multi-consumer log rather than a single-consumer work queue
(FABLE_COMPANION §4.1/§4.2, §4.3(a) explicitly rejects reusing the `outbox`
table directly for this purpose).

Backend selection mirrors the existing dual-backend store convention
(`app.stores.resolve_object_store_port`): ``STORE_BACKEND=memory`` (or no
Postgres DSN configured) uses an in-process append-only list; a resolvable
Postgres DSN uses the real ``heimdal_observation_log`` table. Backend
resolution is fail-loud (KERNEL-03 / I-S4 precedent) -- a configured-but-
unreachable Postgres never silently degrades to memory.
"""

from __future__ import annotations

import json
import os
import threading
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from app.events.schema import OutboxEvent
from app.events.types import HEIMDAL_OBSERVATION_PUBLISHED
from app.heimdal._backend import resolve_heimdal_backend

_TABLE = "heimdal_observation_log"

_MIGRATION_HINT = (
    "heimdal_observation_log schema is migration-owned: run 'alembic upgrade head' "
    "against this database. See app/alembic/versions/ (HEIM observation log migration)."
)


class ObservationLogSchemaMissingError(RuntimeError):
    """Raised when the Postgres backend is selected but the log table/columns are absent."""


class AppendOnlyViolationError(RuntimeError):
    """Raised when a caller attempts to mutate an existing observation row.

    Never raised by this module's own code paths (there is no update/delete
    API) -- it is raised when the Postgres backend surfaces the DB trigger's
    rejection of an UPDATE/DELETE statement issued outside this module (e.g.
    a hand-written migration or an ad hoc SQL client), so the violation is
    reported in the caller's own vocabulary instead of a raw driver error.
    """


@dataclass(frozen=True)
class ObservationRow:
    """One durable, immutable row in the Heimdal observation log."""

    id: str
    topic: str
    idempotency_key: str
    envelope: Dict[str, Any]
    created_at: datetime
    sequence: int


def _normalize_envelope(event: OutboxEvent | Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(event, OutboxEvent):
        return event.model_dump(mode="json", exclude_none=True)
    if isinstance(event, dict):
        return dict(event)
    raise TypeError(f"expected OutboxEvent or dict envelope, got {type(event)!r}")


def _attributed_observation(topic: str, envelope: Dict[str, Any]) -> Dict[str, Any] | None:
    payload = envelope.get("payload")
    if topic != HEIMDAL_OBSERVATION_PUBLISHED or not isinstance(payload, dict):
        return None
    if not payload.get("observation_id") or not (payload.get("attributions") or payload.get("entity_mentions")):
        return None
    return payload


def _check_attribution_upgrade(history: Iterable[dict], incoming: dict) -> None:
    """Compare each stable mention to its last appearance, even across omissions.

    History is newest first. A correction or revision has a new observation_id
    (HEIM-1), so a self-referential lineage field cannot authorize an upgrade.
    """
    pending = {}
    for family in ("attributions", "entity_mentions"):
        for mention in incoming.get(family) or ():
            key = (family, mention["mention_id"])
            if key in pending:
                raise ValueError("duplicate mention ID in observation attribution")
            pending[key] = mention
    for previous in history:
        for family in ("attributions", "entity_mentions"):
            for old in previous.get(family) or ():
                mention = pending.pop((family, old["mention_id"]), None)
                if mention is None:
                    continue
                resolved = mention["resolution"] == "resolved" and old["resolution"] != "resolved"
                confidence = mention.get("confidence")
                if resolved or (confidence is not None and confidence > (old.get("confidence") or 0)):
                    raise ValueError("attribution upgrade requires a new revision or correction event")
        if not pending:
            break


class _MemoryObservationLog:
    """In-process append-only log. Test/dev backend; volatile by design."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: List[ObservationRow] = []
        self._keys: set[str] = set()

    def append(self, *, topic: str, idempotency_key: str, envelope: Dict[str, Any]) -> Optional[ObservationRow]:
        with self._lock:
            if idempotency_key in self._keys:
                return None
            incoming = _attributed_observation(topic, envelope)
            if incoming:
                history = (
                    previous
                    for prior in reversed(self._rows)
                    if (previous := _attributed_observation(prior.topic, prior.envelope))
                    and previous["observation_id"] == incoming["observation_id"]
                )
                _check_attribution_upgrade(history, incoming)
            row = ObservationRow(
                id=idempotency_key,
                topic=topic,
                idempotency_key=idempotency_key,
                envelope=deepcopy(envelope),
                created_at=datetime.now(timezone.utc),
                sequence=len(self._rows),
            )
            self._rows.append(row)
            self._keys.add(idempotency_key)
            return deepcopy(row)

    def read_from(self, sequence: int, *, limit: int | None = None) -> List[ObservationRow]:
        with self._lock:
            rows = [r for r in self._rows if r.sequence >= sequence]
        rows.sort(key=lambda r: r.sequence)
        if limit is not None:
            rows = rows[:limit]
        return deepcopy(rows)

    def count(self) -> int:
        with self._lock:
            return len(self._rows)

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()
            self._keys.clear()


_MEMORY_LOG = _MemoryObservationLog()


def reset_memory_observation_log() -> None:
    """Test-only reset hook, mirroring the other memory-backend reset helpers."""
    _MEMORY_LOG.clear()


def _pg_connect() -> Any:
    import psycopg

    from app.db.dsn import resolve_dsn

    url = os.environ.get("DATABASE_URL") or os.environ.get("DB_DSN")
    if not url:
        raise RuntimeError("DATABASE_URL or DB_DSN not set")
    return psycopg.connect(resolve_dsn(url), autocommit=True)


def _schema_autocreate_enabled() -> bool:
    """Explicit test-fixture opt-in, mirroring KERNEL-04/KERNEL-05 precedent.

    Production/runtime Postgres never auto-creates this table; only test
    environments set STORE_SCHEMA_AUTOCREATE=1 (tests/conftest.py).
    """
    return (os.environ.get("STORE_SCHEMA_AUTOCREATE") or "").strip().lower() in {"1", "true", "yes"}


def _assert_pg_schema(conn: Any) -> None:
    cur = conn.cursor()
    cur.execute("SELECT to_regclass(%s)", (_TABLE,))
    row = cur.fetchone()
    oid = row[0] if row else None
    if not oid:
        raise ObservationLogSchemaMissingError(f"Missing table '{_TABLE}'. {_MIGRATION_HINT}")
    from app.heimdal.trigger_ownership import (
        OBSERVATION_LOG_TRIGGER,
        assert_migration_owned_reject_mutation_trigger,
    )

    assert_migration_owned_reject_mutation_trigger(
        conn,
        OBSERVATION_LOG_TRIGGER,
        error_type=ObservationLogSchemaMissingError,
        migration_hint=_MIGRATION_HINT,
    )


def _bootstrap_pg(conn: Any) -> None:
    if not _schema_autocreate_enabled():
        _assert_pg_schema(conn)
        return
    cur = conn.cursor()
    table_groups = (
        (
            _TABLE,
            (
                "CREATE EXTENSION IF NOT EXISTS pgcrypto",
                f"""
                CREATE TABLE {_TABLE} (
                    id uuid PRIMARY KEY,
                    topic text NOT NULL,
                    payload jsonb NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    sequence bigserial NOT NULL
                )
                """,
                f"CREATE INDEX heimdal_observation_log_seq_idx ON {_TABLE} (sequence)",
                f"CREATE INDEX heimdal_observation_log_topic_idx ON {_TABLE} (topic)",
                """
                CREATE OR REPLACE FUNCTION heimdal_observation_log_reject_mutation()
                RETURNS trigger AS $$
                BEGIN
                    RAISE EXCEPTION 'heimdal_observation_log is append-only (HEIM-1): % is not permitted', TG_OP;
                END;
                $$ LANGUAGE plpgsql
                """,
                f"""
                CREATE TRIGGER heimdal_observation_log_no_update
                BEFORE UPDATE OR DELETE ON {_TABLE}
                FOR EACH ROW EXECUTE FUNCTION heimdal_observation_log_reject_mutation()
                """,
            ),
        ),
    )
    for table_name, statements in table_groups:
        cur.execute("SELECT to_regclass(%s)", (table_name,))
        row = cur.fetchone()
        table_present = bool(row and row[0])
        if table_present:
            continue
        for statement in statements:
            cur.execute(statement)
    _assert_pg_schema(conn)


class _PgObservationLog:
    """Postgres-backed append-only log; append-only enforced by DB trigger."""

    def __init__(self) -> None:
        conn = _pg_connect()
        try:
            _bootstrap_pg(conn)
        finally:
            conn.close()

    def append(self, *, topic: str, idempotency_key: str, envelope: Dict[str, Any]) -> Optional[ObservationRow]:
        conn = _pg_connect()
        try:
            _assert_pg_schema(conn)
            with conn.transaction(), conn.cursor() as cur:
                incoming = _attributed_observation(topic, envelope)
                if incoming:
                    # Serialize the read/check/insert for this observation, including its first write.
                    obs_id = incoming["observation_id"]
                    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (obs_id,))
                    cur.execute(f"SELECT 1 FROM {_TABLE} WHERE id = %s", (idempotency_key,))
                    if cur.fetchone():
                        return None
                    cur.execute(
                        f"""SELECT payload->'payload' FROM {_TABLE}
                            WHERE topic = %s AND payload->'payload'->>'observation_id' = %s
                              AND (payload->'payload' ? 'attributions' OR payload->'payload' ? 'entity_mentions')
                            ORDER BY sequence DESC""",
                        (topic, obs_id),
                    )
                    _check_attribution_upgrade((row[0] for row in cur), incoming)
                cur.execute(
                    f"""
                    INSERT INTO {_TABLE} (id, topic, payload, created_at)
                    VALUES (%s, %s, %s::jsonb, now())
                    ON CONFLICT (id) DO NOTHING
                    RETURNING id, created_at, sequence
                    """,
                    (idempotency_key, topic, json.dumps(envelope)),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                row_id, created_at, sequence = row[0], row[1], row[2]
                return ObservationRow(
                    id=str(row_id),
                    topic=topic,
                    idempotency_key=idempotency_key,
                    envelope=dict(envelope),
                    created_at=created_at,
                    sequence=int(sequence),
                )
        finally:
            conn.close()

    def read_from(self, sequence: int, *, limit: int | None = None) -> List[ObservationRow]:
        conn = _pg_connect()
        try:
            _assert_pg_schema(conn)
            cur = conn.cursor()
            sql = f"SELECT id, topic, payload, created_at, sequence FROM {_TABLE} WHERE sequence >= %s ORDER BY sequence ASC"
            params: tuple[Any, ...] = (sequence,)
            if limit is not None:
                sql += " LIMIT %s"
                params = (sequence, limit)
            cur.execute(sql, params)
            rows = cur.fetchall()
            out: List[ObservationRow] = []
            for row_id, topic, payload, created_at, seq in rows:
                envelope = payload if isinstance(payload, dict) else json.loads(payload)
                out.append(
                    ObservationRow(
                        id=str(row_id),
                        topic=str(topic),
                        idempotency_key=str(row_id),
                        envelope=envelope,
                        created_at=created_at,
                        sequence=int(seq),
                    )
                )
            return out
        finally:
            conn.close()

    def count(self) -> int:
        conn = _pg_connect()
        try:
            _assert_pg_schema(conn)
            cur = conn.cursor()
            cur.execute(f"SELECT count(*) FROM {_TABLE}")
            row = cur.fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def _backend() -> "_MemoryObservationLog | _PgObservationLog":
    if resolve_heimdal_backend() == "pg":
        return _PgObservationLog()
    return _MEMORY_LOG


def append_observation(event: OutboxEvent | Dict[str, Any], *, idempotency_key: str) -> Optional[ObservationRow]:
    """Append one observation event to the log.

    Idempotent by ``idempotency_key`` (derive with
    ``app.services.outbox.derive_idempotency_key``, per publish.py): a
    duplicate key returns ``None`` (no new row written -- mirrors
    ``write_outbox_event``'s ``ON CONFLICT DO NOTHING`` -> ``""`` convention,
    adapted to ``None`` since this store returns rows, not ids). A revision
    or correction must derive a **distinct** key (different content
    fingerprint) to produce a new row -- that discipline lives in
    ``publish.py``, not here.

    There is deliberately no ``update``/``delete`` function in this module.
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError(f"append_observation requires a non-empty idempotency_key, got {idempotency_key!r}")
    envelope = _normalize_envelope(event)
    topic = str(envelope.get("event") or envelope.get("event_type") or "")
    if not topic:
        raise ValueError("observation envelope is missing its topic ('event' field)")
    return _backend().append(topic=topic, idempotency_key=idempotency_key, envelope=envelope)


def read_observations_from(sequence: int, *, limit: int | None = None) -> List[ObservationRow]:
    """Read all observations at or after ``sequence``, in log order.

    Read-only. Consumers must use this function (or the cursor-scoped
    ``app.heimdal.cursor_store``/``app.heimdal.publish`` helpers built on it)
    -- never import a backend-specific store class directly, and never
    reach into the table with hand-written SQL, so the seam stays
    cursor-shaped (issue Constraints: "no direct DB imports across
    boundaries").
    """
    if sequence < 0:
        raise ValueError(f"sequence must be >= 0, got {sequence}")
    return _backend().read_from(sequence, limit=limit)


def count_observations() -> int:
    """Total row count in the log (diagnostic/test helper)."""
    return _backend().count()


__all__ = [
    "AppendOnlyViolationError",
    "ObservationLogSchemaMissingError",
    "ObservationRow",
    "append_observation",
    "count_observations",
    "read_observations_from",
    "reset_memory_observation_log",
]
