from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import uuid as uuid_module
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Generator, Iterator, Literal, Mapping, Optional, Tuple

from app.config.database import DatabaseCredentialError, explicit_runtime_database_url
from app.db.errors import OutboxSchemaMissingError
from app.events.models import Event, new_event
from app.events.provenance import EventProvenance
from app.events.schema import OutboxEvent
from app.events.topic_schema_registry import (
    LEGACY_UNTAGGED_V0,
    TopicSchemaViolation,
    baseline_schema_ref,
    current_schema_ref,
    is_registered_topic,
    validate_topic_payload,
)
from app.instance.binding_ids import (
    COMPATIBILITY_BINDING_ID,
    OUTBOX_GLOBAL_BINDING_ID,
    OUTBOX_QUARANTINE_BINDING_ID,
)
from app.instance.scalar_binding_runtime import resolve_scalar_binding_runtime
from app.outbox.dispatch_topics import (
    INDEX_EFFECT_STARTED, INDEX_PREFLIGHT_FAILED, INDEX_SINGLETON_EFFECT_TOPIC,
    SINGLETON_EFFECT_TOPICS, SINGLETON_GUARD_META, SINGLETON_GUARD_VERSION,
)
from app.outbox.producers import (
    CONTEXT_ACTIVE,
    CONTEXT_BINDING_RUNTIME,
    CONTEXT_GLOBAL,
    CONTEXT_NO_BINDING_RUNTIME,
    DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS,
    OUTBOX_ENVELOPE_VERSION,
    ROUTING_GLOBAL,
    ROUTING_VAULT_BOUND,
    EmissionContext,
    OutboxProducerRoutingError,
    current_emission_context,
    require_registered_producer,
)

_LOGGER = logging.getLogger(__name__)


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)


class JsonlOutboxEventIdConflictError(RuntimeError):
    """Raised when one JSONL outbox path maps an event id to new content."""


class JsonlOutboxCorruptionError(RuntimeError):
    """Raised when a JSONL outbox cannot be inspected safely before append."""


def _reject_duplicate_json_object_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    """Build one JSON object while refusing ambiguous repeated keys."""

    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise JsonlOutboxCorruptionError(
                f"JSON contains duplicate object key: {key}"
            )
        result[key] = value
    return result


def loads_json_without_duplicate_keys(raw: str | bytes | bytearray) -> Any:
    """Decode JSON without silently choosing one value for a repeated key.

    ``object_pairs_hook`` is invoked for every object in the document, so the
    rejection also covers nested authority evidence rather than only its outer
    event envelope.
    """

    return json.loads(raw, object_pairs_hook=_reject_duplicate_json_object_keys)

# Optional DB helpers (tests kan ge FakeConn). Import the real implementations
# from app.db.db directly: the package-level names (`from app.db import
# conn_rw`) resolve through app/db/__init__.py::__getattr__ to the permanent
# psycopg-free smoke stub in app/db/sqlalchemy.py (#30), whose conn_rw always
# raises and whose ensure_schema is a no-op — the same stub-binding defect
# vault_sync fixed in #2937 (#3930). The try/except keeps this module
# importable where psycopg or the settings stack is unavailable.
try:
    from app.db.db import conn_rw, ensure_schema  # type: ignore
except Exception:  # pragma: no cover
    conn_rw = None  # type: ignore

    def ensure_schema(_):  # type: ignore
        return None


# The outbox table this module owns (Alembic revision f3a1c9d2e4b7, KERNEL-05).
_OUTBOX_COLUMNS = (
    "id",
    "topic",
    "payload",
    "created_at",
    "delivered_at",
    "attempts",
    "vault_binding_id",
    "legacy_key",
)

_OUTBOX_MIGRATION_HINT = (
    "Outbox schema is migration-owned (KERNEL-05, #2850): run 'alembic upgrade head' "
    "against this database. See docs/DB_SCHEMA.md :: DB outbox."
)


def _outbox_schema_autocreate_enabled() -> bool:
    """Explicit test-fixture opt-in for create-on-demand outbox schema.

    Production/runtime Postgres never auto-creates the outbox table; only test
    environments set STORE_SCHEMA_AUTOCREATE=1 (see tests/conftest.py), mirroring
    the KERNEL-04 (#2766) precedent for the store_* tables.
    """
    return (os.environ.get("STORE_SCHEMA_AUTOCREATE") or "").strip().lower() in {"1", "true", "yes"}


def _assert_outbox_schema(conn: Any) -> None:
    """Fail loud when the migration-owned outbox schema is absent.

    Raises ``OutboxSchemaMissingError`` — classified transient by the outbox
    worker dispatch path (``_is_transient_dispatch_error``'s generic
    ``is_transient`` marker check): schema-missing is a boot-ordering condition
    on a fresh stack (alembic runs in api/agent-service boot; the worker
    depends only on the db service), so it must crash-retry under supervision,
    never spend poison budget or dead-letter.
    """
    cur = _exec(conn, "SELECT to_regclass('outbox')::oid AS oid")
    row = cur.fetchone() if hasattr(cur, "fetchone") else None
    oid = None
    if row is not None:
        oid = row[0] if not isinstance(row, dict) else row.get("oid")
    if not oid:
        raise OutboxSchemaMissingError(f"Missing table 'outbox' in the configured Postgres. {_OUTBOX_MIGRATION_HINT}")
    cur = _exec(
        conn,
        "SELECT attname AS column_name FROM pg_attribute "
        "WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped",
        (oid,),
    )
    rows = cur.fetchall() if hasattr(cur, "fetchall") else []
    present = {(r[0] if not isinstance(r, dict) else r.get("column_name")) for r in rows}
    missing_columns = [col for col in _OUTBOX_COLUMNS if col not in present]
    if missing_columns:
        raise OutboxSchemaMissingError(
            f"outbox table is missing column(s) {missing_columns}. {_OUTBOX_MIGRATION_HINT}"
        )


def _open_conn():
    """Open a connection for a single self-owned outbox statement.

    Prefers the canonical ``app.db.db.conn_rw`` (canonical DSN resolution,
    dict-row cursors) switched to autocommit: every self-opened caller in this
    module is single-statement and never calls ``commit()``, and psycopg3
    rolls back uncommitted work on ``close()`` — handing back conn_rw's
    manual-commit connection unchanged would silently lose these writes
    (#3930). Callers that need multi-statement transactions pass their own
    connection (or use :func:`open_outbox_txn_conn`) and own the commit.

    Falls back to a plain env-DSN ``psycopg.connect`` when the canonical
    helper is unavailable or cannot connect.
    """
    if conn_rw:
        try:
            conn = conn_rw()
        except DatabaseCredentialError:
            raise
        except Exception:
            pass
        else:
            conn.autocommit = True
            return conn
    import psycopg

    url = os.environ.get("DATABASE_URL") or os.environ.get("DB_DSN")
    if not url:
        raise RuntimeError("DATABASE_URL or DB_DSN not set")
    from app.db.dsn import resolve_dsn

    url = resolve_dsn(url)
    return psycopg.connect(url, autocommit=True)


def _self_owned_database_is_named() -> bool:
    """Whether the environment names a database for a self-owned outbox write.

    Resolved through ``app.config.database``, the SAME module ``conn_rw()``
    resolves its DSN with (``app/db/db.py::_psycopg_dsn`` ->
    ``resolve_runtime_database_url(os.environ)``), so the skip decision cannot
    be narrower than the connection it stands in for.

    Reading ``DATABASE_URL``/``DB_DSN`` directly was that narrower predicate
    (#4214 D1): ``resolve_runtime_database_url`` also honours
    ``PKM_DB_HOST``/``PKM_DB_PORT``/``PKM_DB_NAME_*``/``POSTGRES_*``, so a
    runtime that named its database through those keys resolved to a real,
    reachable connection while the skip predicate reported "unconfigured" and
    dropped the write, returning ``""`` — the value this contract defines as
    success/dedup. ``False`` here now means one thing only: every input the
    resolver would use is a built-in default, so the DSN it hands back is the
    compose-shaped fallback nobody named, and connecting to it is exactly the
    stalling DNS lookup #4064 exists to avoid.
    """
    return explicit_runtime_database_url(os.environ) is not None


def queue_configured() -> bool:
    """Whether this process names a durable outbox backend without probing it."""

    return _self_owned_database_is_named() or (os.getenv("STORE_BACKEND") or "").strip().lower() == "pg"


def _self_owned_outbox_write_policy(
    *,
    backend: str | None,
    dsn_configured: bool,
    required_db: bool,
) -> Literal["connect", "skip"]:
    """Resolve one self-owned outbox write without probing the database.

    ``conn_rw`` synthesizes a compose-shaped DSN even when the active store is
    memory-backed and nobody named a database.  A best-effort outbox emission
    must not trigger that fallback: DNS resolution happens before a connection
    failure can be caught and can stall a non-pg test run.  An optional
    explicit-memory write therefore skips even if a stale DSN remains in the
    environment.

    With no explicit backend, a named database is still a durability request and
    retains the existing Postgres write path.  ``dsn_configured`` MUST be
    resolved by :func:`_self_owned_database_is_named` so this decision and the
    connection read the same source (#4214 D1).  A caller that has already
    resolved required DB-outbox intent overrides the optional memory shortcut
    and must observe connection failures.  Callers that supply ``conn`` own
    their transaction and bypass this self-owned policy entirely.
    """
    normalized_backend = (backend or "").strip().lower()
    if normalized_backend and normalized_backend not in {"memory", "pg"}:
        raise RuntimeError(
            f"Store backend '{normalized_backend}' is not supported: set STORE_BACKEND "
            "to 'pg' or 'memory' (explicit opt-in to volatile state), or unset it to "
            "resolve from DATABASE_URL/DB_DSN."
        )
    if required_db or normalized_backend == "pg":
        return "connect"
    if normalized_backend == "memory":
        return "skip"
    return "connect" if dsn_configured else "skip"


def self_owned_write_would_skip(*, required_db: bool = False) -> bool:
    """Whether a self-owned write with this durability intent would skip the DB.

    Producers whose ``""`` return is otherwise indistinguishable from a
    deduplicated insert use this to decide whether they may finalize durable
    state (a cursor, a snapshot, a "purged" counter) on the strength of that
    return. Delegates to :func:`_self_owned_outbox_write_policy` with exactly
    the inputs :func:`write_outbox_event` resolves, so it can never disagree
    with the decision the write itself makes.

    Producers that HAVE a compensating sink (a JSONL append that survives the
    skip) do not need this: their durability does not rest on the DB row.
    """
    return (
        _self_owned_outbox_write_policy(
            backend=os.environ.get("STORE_BACKEND"),
            dsn_configured=_self_owned_database_is_named(),
            required_db=required_db,
        )
        == "skip"
    )


def open_outbox_txn_conn():
    """Open one manual-commit canonical connection for multi-statement outbox bookkeeping.

    The outbox worker uses this to commit ``bump_outbox_attempts`` + the
    dead-letter audit insert + ``ack_outbox`` as ONE transaction (#3930):
    with per-call autocommit connections a crash between those statements
    strands partial poison bookkeeping (a row durably ``attempts == max`` yet
    undelivered) and duplicates the dead-letter audit row under the next
    attempt-scoped idempotency key on the retry cycle.

    Requires the database to be named explicitly by the environment
    (``DATABASE_URL``/``DB_DSN``/``STORE_BACKEND=pg``, mirroring the worker's
    ``_use_db_outbox``); otherwise returns ``None`` and callers degrade to the
    historical per-call autocommit sequence. The explicit-env gate keeps
    non-pg test runs hermetic: ``conn_rw`` falls back to ``settings.db_dsn``,
    which could reach a real local database the test run never named. Returns
    ``None`` (never raises) when the helper is unavailable or the connect
    fails — the degraded path preserves at-least-once semantics. Unlike
    :func:`_open_conn`, this has no plain-DSN fallback: a ``conn_rw`` failure
    with the DB explicitly configured (as opposed to simply unconfigured)
    silently reintroduces the non-atomic bookkeeping this function exists to
    avoid, so that case is logged to distinguish it from the expected
    unconfigured short-circuit above.
    """
    if not conn_rw:
        return None
    backend = (os.environ.get("STORE_BACKEND") or "").strip().lower()
    # Resolved through the same helper the self-owned policy and conn_rw use
    # (#4214 D1). Reading DATABASE_URL/DB_DSN directly was narrower than the
    # connection: a runtime naming its database through PKM_DB_*/POSTGRES_*
    # short-circuited to None here and silently degraded the worker's poison
    # bookkeeping to the non-atomic per-call sequence #3930 exists to avoid.
    if backend != "pg" and not _self_owned_database_is_named():
        return None
    try:
        return conn_rw()
    except Exception:
        _LOGGER.warning(
            "open_outbox_txn_conn: DB is configured but conn_rw() failed; "
            "poison-path bookkeeping degrades to the non-atomic per-call sequence",
            exc_info=True,
        )
        return None


def _use_conn(maybe_conn: Any) -> Tuple[Any, bool]:
    """Return (conn, should_close)."""
    if maybe_conn is None:
        return _open_conn(), True
    return maybe_conn, False


def _exec(conn: Any, sql: str, params: tuple = ()) -> Any:
    if hasattr(conn, "cursor"):
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur
    if hasattr(conn, "execute"):
        return conn.execute(sql, params)

    class _Dummy:
        def fetchone(self):
            return None

        def fetchall(self):
            return []

    return _Dummy()


def _row_value(row: Any, index: int, key: str | None = None) -> Any:
    """Return a column value from a fetched row, tolerating either shape.

    ``_open_conn()``'s canonical ``conn_rw`` path (and callers such as
    ``app.services.vault_sync`` handing in their own connection) yields
    ``dict_row`` rows; the plain-psycopg env fallback yields tuple rows.
    Index into either shape by the column's positional index or its
    select-list name. When
    ``key`` is omitted (unaliased aggregate expressions such as ``count(*)``
    whose dict key is unpredictable), fall back to positional order on the
    dict's values.
    """
    if isinstance(row, dict):
        if key is not None:
            return row[key]
        return list(row.values())[index]
    return row[index]


def bootstrap(conn: Any = None) -> None:
    """Initiera outbox-tabellen. Valfritt extern conn för tester.

    Assert-only outside tests (KERNEL-05, #2850): the outbox schema is
    migration-owned (Alembic revision f3a1c9d2e4b7). A Postgres-backed runtime
    with a missing outbox table/column raises ``OutboxSchemaMissingError`` with
    a "run alembic upgrade head" hint instead of creating schema imperatively.
    Test environments opt in to the historical create-on-demand behavior via
    ``STORE_SCHEMA_AUTOCREATE=1`` (the same fixture-flag precedent KERNEL-04,
    #2766 established for the store_* tables; see
    tests/conftest.py::store_schema_autocreate_for_pg_tests).
    """
    conn, close = _use_conn(conn)
    try:
        # No longer swallowed (KERNEL-05, #2850): a failure here must surface,
        # not silently mask a broken connection/legacy-schema seam.
        ensure_schema(conn)  # type: ignore[arg-type]
        if not _outbox_schema_autocreate_enabled():
            _assert_outbox_schema(conn)
            return
        table_groups = (
            (
                "outbox",
                (
                    "create extension if not exists pgcrypto",
                    """
                    create table outbox (
                        id uuid primary key default gen_random_uuid(),
                        topic text not null,
                        payload jsonb not null,
                        created_at timestamptz not null default now(),
                        delivered_at timestamptz,
                        attempts int not null default 0,
                        vault_binding_id text not null default 'legacy-compatibility-binding',
                        legacy_key uuid
                    )""",
                    "create index outbox_created_idx on outbox (created_at)",
                    "create index outbox_delivered_idx on outbox (delivered_at)",
                ),
            ),
        )
        for table_name, statements in table_groups:
            # A later search_path relation must not suppress fixture creation
            # in the active schema. PostgreSQL quotes both identifiers here.
            cur = _exec(
                conn,
                "SELECT to_regclass(quote_ident(current_schema()) || '.' || quote_ident(%s))::oid AS oid",
                (table_name,),
            )
            row = cur.fetchone() if hasattr(cur, "fetchone") else None
            table_present = bool(
                row.get("oid") if isinstance(row, dict) else (row[0] if row else None)
            )
            if table_present:
                continue
            for statement in statements:
                _exec(conn, statement)
        _assert_outbox_schema(conn)
    finally:
        if close:
            conn.close()


def event_source_name(value: Any, *, default: str = "app") -> str:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or default
    component = getattr(value, "component", None)
    if component:
        return str(component)
    return default


def event_payload_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json")
        return dict(dumped) if isinstance(dumped, dict) else {}
    if hasattr(value, "dict"):
        dumped = value.dict()  # type: ignore[call-arg]
        return dict(dumped) if isinstance(dumped, dict) else {}
    try:
        return dict(value)
    except Exception:
        return {}


def coerce_outbox_event(event: Any, *, default_source: str = "app") -> OutboxEvent | None:
    if isinstance(event, OutboxEvent):
        return event
    if isinstance(event, Event):
        return OutboxEvent(
            event=event.event_type,
            event_id=event.event_id,
            trace_id=event.trace_id or "",
            source=event_source_name(event.source, default=default_source),
            timestamp=event.created_at,
            payload=event_payload_dict(event.payload),
            context_dimensions=getattr(event, "context_dimensions", None),
        )
    event_name = getattr(event, "event", None) or getattr(event, "event_type", None)
    if not event_name:
        return None
    payload = event_payload_dict(getattr(event, "payload", None))
    trace_id = getattr(event, "trace_id", None) or ""
    event_id = getattr(event, "event_id", None) or ""
    timestamp = getattr(event, "timestamp", None) or getattr(event, "created_at", None) or ""
    return OutboxEvent(
        event=str(event_name),
        event_id=str(event_id),
        trace_id=str(trace_id),
        source=event_source_name(getattr(event, "source", None), default=default_source),
        timestamp=str(timestamp),
        payload=payload,
    )


def serialize_outbox_record(event: Any, *, default_source: str = "app") -> dict[str, Any] | None:
    if isinstance(event, dict):
        return dict(event)
    if hasattr(event, "model_dump"):
        dumped = event.model_dump(mode="json", exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    coerced = coerce_outbox_event(event, default_source=default_source)
    if coerced is None:
        return None
    return coerced.model_dump(mode="json", exclude_none=True)


def _canonical_jsonl_outbox_path(outbox_path: Path) -> Path:
    """Resolve aliases before deriving the lock and accessing the outbox."""

    return Path(outbox_path).expanduser().resolve(strict=False)


@contextmanager
def jsonl_outbox_append_lock(outbox_path: Path) -> Iterator[Path]:
    """Serialize JSONL read/check/append sequences for one outbox path.

    The sidecar lock is shared by every JSONL producer through
    :func:`append_jsonl_outbox_event`.  Callers that must inspect the file before
    appending (for example deterministic receipt emitters) hold this context and
    pass ``_lock_held=True`` to the append helper.
    """

    canonical_path = _canonical_jsonl_outbox_path(outbox_path)
    canonical_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = canonical_path.with_name(f".{canonical_path.name}.append.lock")
    with lock_path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield canonical_path
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _jsonl_outbox_read_lock(outbox_path: Path) -> Iterator[Path]:
    """Use an existing append lock without creating or changing filesystem state."""

    canonical_path = _canonical_jsonl_outbox_path(outbox_path)
    lock_path = canonical_path.with_name(f".{canonical_path.name}.append.lock")
    try:
        handle = lock_path.open("r", encoding="utf-8")
    except FileNotFoundError:
        yield canonical_path
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        yield canonical_path
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _append_jsonl_outbox_event_unlocked(
    outbox_path: Path, record: dict[str, Any]
) -> None:
    data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    descriptor = os.open(
        outbox_path,
        os.O_APPEND | os.O_CREAT | os.O_WRONLY,
        0o600,
    )
    try:
        written = os.write(descriptor, data)
        if written != len(data):
            raise OSError("partial JSONL outbox append")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_jsonl_records_unlocked(
    outbox_path: Path,
    *,
    max_bytes: int | None = None,
    repair_final_delimiter: bool = True,
) -> list[dict[str, Any]]:
    """Read and safely repair one final complete unterminated record."""

    try:
        if max_bytes is not None and max_bytes > 0:
            size = outbox_path.stat().st_size
            if size > max_bytes:
                with outbox_path.open("rb") as handle:
                    handle.seek(size - max_bytes)
                    raw = handle.read()
                first_delimiter = raw.find(b"\n")
                if first_delimiter < 0:
                    raise JsonlOutboxCorruptionError(
                        "JSONL outbox bounded read cannot identify a complete record: "
                        f"{outbox_path}"
                    )
                raw = raw[first_delimiter + 1 :]
            else:
                raw = outbox_path.read_bytes()
        else:
            raw = outbox_path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise JsonlOutboxCorruptionError(
            f"JSONL outbox cannot be inspected safely: {outbox_path}"
        ) from exc
    if not raw:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonlOutboxCorruptionError(
            f"JSONL outbox is not valid UTF-8: {outbox_path}"
        ) from exc

    records: list[dict[str, Any]] = []
    # JSONL records are newline-delimited by the byte 0x0A delimiter only.
    # ``str.splitlines`` also treats valid JSON characters such as U+2028 as
    # delimiters, which could permanently wedge an otherwise healthy outbox.
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            existing = loads_json_without_duplicate_keys(line)
        except (TypeError, ValueError) as exc:
            raise JsonlOutboxCorruptionError(
                f"JSONL outbox contains malformed JSON: {outbox_path}"
            ) from exc
        if not isinstance(existing, dict):
            raise JsonlOutboxCorruptionError(
                f"JSONL outbox record is not an object: {outbox_path}"
            )
        records.append(existing)

    if repair_final_delimiter and not raw.endswith(b"\n"):
        try:
            with outbox_path.open("ab") as handle:
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise JsonlOutboxCorruptionError(
                f"JSONL outbox final delimiter cannot be repaired: {outbox_path}"
            ) from exc
    return records


def read_jsonl_outbox_records(
    outbox_path: Path,
    *,
    _lock_held: bool = False,
    max_bytes: int | None = None,
    read_only: bool = False,
) -> list[dict[str, Any]]:
    """Read JSONL records under the append lock or a non-mutating read-only view."""

    if _lock_held:
        return _read_jsonl_records_unlocked(
            _canonical_jsonl_outbox_path(outbox_path), max_bytes=max_bytes
        )
    if read_only and max_bytes is None:
        return list(iter_jsonl_outbox_records(outbox_path))
    if read_only:
        with _jsonl_outbox_read_lock(outbox_path) as canonical_path:
            return _read_jsonl_records_unlocked(
                canonical_path,
                max_bytes=max_bytes,
                repair_final_delimiter=False,
            )
    with jsonl_outbox_append_lock(outbox_path) as canonical_path:
        return _read_jsonl_records_unlocked(canonical_path, max_bytes=max_bytes)


def iter_jsonl_outbox_records(outbox_path: Path) -> Generator[dict[str, Any], None, None]:
    """Traverse complete JSONL history read-only, holding only the current line.

    Retain the existing read-lock and UTF-8/object validation rules. A complete
    final record without LF is readable, but is never repaired here. Callers
    must finish traversal before treating the projection as complete and close
    the iterator if they stop early.
    """

    with _jsonl_outbox_read_lock(outbox_path) as canonical_path:
        try:
            handle = canonical_path.open("rb")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise JsonlOutboxCorruptionError(
                f"JSONL outbox cannot be inspected safely: {canonical_path}"
            ) from exc
        try:
            with handle:
                # Binary iteration splits only on LF, never on Unicode line
                # separators that are valid content inside a JSON string.
                for raw in handle:
                    try:
                        line = raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise JsonlOutboxCorruptionError(
                            f"JSONL outbox is not valid UTF-8: {canonical_path}"
                        ) from exc
                    if not line.strip():
                        continue
                    try:
                        record = loads_json_without_duplicate_keys(line)
                    except (TypeError, ValueError) as exc:
                        raise JsonlOutboxCorruptionError(
                            f"JSONL outbox contains malformed JSON: {canonical_path}"
                        ) from exc
                    if not isinstance(record, dict):
                        raise JsonlOutboxCorruptionError(
                            f"JSONL outbox record is not an object: {canonical_path}"
                        )
                    yield record
        except OSError as exc:
            raise JsonlOutboxCorruptionError(
                f"JSONL outbox cannot be inspected safely: {canonical_path}"
            ) from exc


def append_jsonl_record(
    outbox_path: Path,
    record: Mapping[str, Any],
    *,
    require_event_id: bool = False,
    _lock_held: bool = False,
) -> bool:
    """Append one JSON object through the shared integrity/uniqueness seam."""

    normalized = dict(record)
    event_id = normalized.get("event_id")
    if require_event_id and (not isinstance(event_id, str) or not event_id.strip()):
        raise ValueError("JSONL outbox events require a non-empty event_id")

    def append_locked(canonical_path: Path) -> None:
        records = _read_jsonl_records_unlocked(canonical_path)
        if isinstance(event_id, str) and event_id.strip():
            first_match: dict[str, Any] | None = None
            for existing in records:
                if existing.get("event_id") != event_id:
                    continue
                if first_match is None:
                    first_match = existing
                elif existing != first_match:
                    raise JsonlOutboxEventIdConflictError(
                        f"JSONL outbox already contains conflicting duplicate event_id: {event_id}"
                    )
                if existing != normalized:
                    raise JsonlOutboxEventIdConflictError(
                        f"JSONL outbox event_id maps to different content: {event_id}"
                    )
            if first_match is not None:
                return
        _append_jsonl_outbox_event_unlocked(canonical_path, normalized)

    if _lock_held:
        append_locked(_canonical_jsonl_outbox_path(outbox_path))
    else:
        with jsonl_outbox_append_lock(outbox_path) as canonical_path:
            append_locked(canonical_path)
    return True


def append_jsonl_outbox_event(
    outbox_path: Path,
    event: Any,
    *,
    default_source: str = "app",
    _lock_held: bool = False,
) -> bool:
    record = serialize_outbox_record(event, default_source=default_source)
    if record is None:
        return False
    return append_jsonl_record(
        outbox_path, record, require_event_id=True, _lock_held=_lock_held
    )


def _coerce_event(event: Event | OutboxEvent) -> Event:
    if isinstance(event, Event):
        return event
    payload = event_payload_dict(getattr(event, "payload", None))
    meta = getattr(event, "meta", None)
    provenance = meta.get("instance_provenance") if isinstance(meta, dict) else None
    instance_id = provenance.get("instance_id") if isinstance(provenance, dict) else None
    return new_event(
        event_type=event.event,
        payload=dict(payload),
        context_dimensions=getattr(event, "context_dimensions", None),
        trace_id=event.trace_id,
        source=event_source_name(getattr(event, "source", None), default="app"),
        event_id=event.event_id,
        created_at=event.timestamp,
        meta=dict(meta) if isinstance(meta, dict) else None,
        instance_id=str(instance_id) if instance_id is not None else None,
        event_provenance=_configured_event_provenance(),
    )


# Fixed UUIDv5 namespace for deterministic outbox idempotency keys (KERNEL-02).
# Changing this value changes every derived key and breaks replay dedup — never rotate it.
OUTBOX_IDEMPOTENCY_NAMESPACE = uuid_module.UUID("6f0f5a5e-2764-5b8e-9d3a-1c9e02764a02")

# Canonical content-fingerprint label for emissions keyed on their own
# ``event_id`` (panel projections, capture receipts, index-embedding requests).
# Honest scope: event_id is random per constructed event, so this dedups only
# a double-insert of the SAME in-memory event object (producer retry after a
# partial failure) — it does NOT dedup a logical re-emission that rebuilds the
# event. Logical replay dedup requires a content-derived fingerprint, adopted
# per-topic as each topic's semantics allow.
EVENT_ID_FINGERPRINT = "event-id"


def derive_idempotency_key(topic: str, source_id: str, content_fingerprint: str) -> str:
    """Derive the deterministic outbox idempotency key for one logical emission.

    The single shared derivation scheme (KERNEL-02, audit invariant I-E1):
    ``uuid5(namespace, sha256(topic \\x1f source_id \\x1f content_fingerprint))``.
    Producers must not invent ad-hoc key schemes; choose the fingerprint
    deliberately per topic:

    - ingest events: ``source_id`` = note uuid/path, fingerprint = content hash
      plus a per-observation marker (the observed file mtime). Dedup scope is
      the SAME OBSERVATION (crash/retry re-emission), never all-time content
      recurrence: an A→B→A revert is a new observation (new stat mtime) and
      MUST emit — a bare content key would swallow it against the original A
      row (over-dedup = silent projection divergence, worse than duplicates).
      Suppressing no-op emissions (pure metadata touch) is the upstream change
      detector's job (hash comparison), not the key's.
    - watcher-run audit events: ``source_id`` = relative path, fingerprint =
      run-window payload hash (mtime + content hash)
    - retry / dead-letter events: ``source_id`` = original outbox/event id,
      fingerprint = attempt-scoped (``retry:<n>`` / ``poison:<attempts>``) so
      genuine re-emissions are NOT swallowed
    - event-id-keyed emissions: ``source_id`` = the event's ``event_id``,
      fingerprint = :data:`EVENT_ID_FINGERPRINT`. This protects against
      double-insert of the same constructed event only, not logical replay
      (event_id is random per construction); move such topics to content-derived
      fingerprints as their semantics allow.
    """
    parts = {"topic": topic, "source_id": source_id, "content_fingerprint": content_fingerprint}
    for name, value in parts.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"derive_idempotency_key requires a non-empty string {name!r}, got {value!r}")
    digest = hashlib.sha256("\x1f".join((topic, source_id, content_fingerprint)).encode("utf-8")).hexdigest()
    return str(uuid_module.uuid5(OUTBOX_IDEMPOTENCY_NAMESPACE, digest))


def derive_binding_scoped_idempotency_key(
    topic: str,
    vault_binding_id: str,
    legacy_key: str,
) -> str:
    """Derive the post-cutover row id without changing the legacy namespace.

    ``legacy_key`` is the unchanged key produced by the existing per-topic
    derivation.  Folding that durable identity together with the binding keeps
    equal logical emissions independent across bindings while preserving the
    fixed :data:`OUTBOX_IDEMPOTENCY_NAMESPACE`.
    """
    return derive_idempotency_key(topic, vault_binding_id, legacy_key)


def _resolve_outbox_vault_binding_id(vault_binding_id: str | None) -> str:
    """Resolve the one binding at the outbox choke point.

    Existing 05A compatibility producers intentionally omit the binding and
    resolve to the single scalar compatibility identity here.  Native callers
    pass their already-authorized binding explicitly.  The quarantine marker
    is evidence-only and can never be selected by a producer.
    """
    if vault_binding_id is None:
        runtime = resolve_scalar_binding_runtime()
        return runtime.vault_binding_id if runtime is not None else COMPATIBILITY_BINDING_ID
    if not isinstance(vault_binding_id, str) or not vault_binding_id.strip():
        raise ValueError(f"write_outbox_event requires a non-empty vault_binding_id, got {vault_binding_id!r}")
    resolved = vault_binding_id.strip()
    if resolved == OUTBOX_QUARANTINE_BINDING_ID:
        raise ValueError("the outbox quarantine marker cannot authorize an emission")
    if resolved != OUTBOX_GLOBAL_BINDING_ID:
        runtime = resolve_scalar_binding_runtime(requested_binding_id=resolved)
        if runtime is not None:
            return runtime.vault_binding_id
    return resolved


def payload_fingerprint(payload: Mapping[str, Any] | None, *, exclude: tuple[str, ...] = ("trace_id",)) -> str:
    """Stable sha256 fingerprint of an event payload for key derivation.

    Canonical JSON (sorted keys) over the payload minus volatile keys
    (``trace_id`` by default) so a retried emission of the same content maps to
    the same idempotency key while changed content produces a new one.
    """
    source = {k: v for k, v in dict(payload or {}).items() if k not in exclude}
    canonical = json.dumps(source, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_BINDING_STAMP_KEYS = (
    "vault_binding_id",
    "binding_authority",
    "binding_authorization_epoch",
    "binding_revision",
    "vault_root",
)


def _binding_context_envelope_meta(
    meta: Mapping[str, Any] | None,
    *,
    routing_class: str,
    resolved_binding_id: str,
    binding_runtime: Any,
    emission_context: EmissionContext | None,
    producer: str | None,
    legacy_key: str,
    scoped_key: str,
) -> dict[str, Any]:
    """Build the MVR-05D versioned envelope over a copy of the event meta.

    Binding facts inherited from a re-emitted source event are discarded and
    re-derived here, so a stale stamp can never survive into a new row.
    """
    stamped = {
        key: value for key, value in dict(meta or {}).items() if key not in _BINDING_STAMP_KEYS
    }
    stamped["vault_binding_id"] = resolved_binding_id
    if binding_runtime is not None:
        stamped.update(
            {
                "vault_binding_id": binding_runtime.vault_binding_id,
                "binding_authority": binding_runtime.authority,
                "binding_authorization_epoch": binding_runtime.authorization_epoch,
                "binding_revision": binding_runtime.binding_revision,
                "vault_root": str(binding_runtime.root),
            }
        )
    if routing_class == ROUTING_GLOBAL:
        context: dict[str, Any] = {
            "kind": CONTEXT_GLOBAL,
            "context_id": None,
            "context_generation": None,
        }
    elif emission_context is not None:
        context = {
            "kind": CONTEXT_ACTIVE,
            "context_id": emission_context.context_id,
            "context_generation": emission_context.context_generation,
        }
    else:
        context = {
            "kind": (
                CONTEXT_BINDING_RUNTIME
                if binding_runtime is not None
                else CONTEXT_NO_BINDING_RUNTIME
            ),
            "context_id": None,
            "context_generation": None,
        }
    stamped.update(
        {
            "outbox_envelope": OUTBOX_ENVELOPE_VERSION,
            "routing_class": routing_class,
            "outbox_producer": producer,
            "producer_context": context,
            "idempotency": {
                "legacy_key": _canonical_uuid_text(legacy_key),
                "binding_scoped_key": scoped_key,
            },
        }
    )
    return stamped


def _canonical_uuid_text(value: str) -> str:
    """The ``legacy_key::text`` form PostgreSQL compares the envelope against."""
    try:
        return str(uuid_module.UUID(value))
    except ValueError:
        return value


def binding_envelope_is_dispatchable(message: Mapping[str, Any]) -> bool:
    """Whether a polled vault-bound row carries a complete MVR-05D envelope.

    Mirrors the SQL predicate in :func:`poll_outbox_one`; the worker re-checks
    it under the shared binding lease as defense in depth.
    """
    event = message.get("event")
    meta = getattr(event, "meta", None)
    if not isinstance(meta, Mapping):
        return False
    context = meta.get("producer_context")
    idempotency = meta.get("idempotency")
    row_binding = str(message.get("vault_binding_id") or "")
    return (
        meta.get("outbox_envelope") == OUTBOX_ENVELOPE_VERSION
        and meta.get("routing_class") == ROUTING_VAULT_BOUND
        and meta.get("vault_binding_id") == row_binding
        and isinstance(context, Mapping)
        and context.get("kind") in DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS
        and isinstance(idempotency, Mapping)
        and idempotency.get("binding_scoped_key") == str(message.get("id") or "")
        and bool(idempotency.get("legacy_key"))
    )


def _validate_and_stamp_schema(envelope: Event, payload_schema: str | None) -> Event:
    """Validate a registered-topic payload before insert and stamp its schema ref.

    Stamping happens on a copy: ``envelope`` may be the caller's own ``Event``
    instance (isinstance branch in ``_coerce_event``) and must not be mutated.
    """
    topic = envelope.event_type
    if payload_schema == LEGACY_UNTAGGED_V0:
        # Re-emission of a pre-registry row keeps the untagged-v0 log-only
        # rule: never hard-fail and never stamp (#5704).
        try:
            validate_topic_payload(topic, envelope.payload, schema_ref=baseline_schema_ref(topic))
        except TopicSchemaViolation as violation:
            _LOGGER.warning(
                "outbox write schema violation on grandfathered (v0) re-emission topic=%s reason=%s",
                topic,
                violation.reason,
            )
        return envelope
    validate_topic_payload(topic, envelope.payload, schema_ref=payload_schema)
    stamped_meta = dict(envelope.meta or {})
    stamped_meta["payload_schema"] = payload_schema or current_schema_ref(topic)
    return envelope.model_copy(update={"meta": stamped_meta})


def write_outbox_event(
    event: Event | OutboxEvent,
    conn: Any = None,
    *,
    idempotency_key: str,
    vault_binding_id: str | None = None,
    required_db: bool = False,
    payload_schema: str | None = None,
    producer: str | None = None,
) -> str:
    """Insert one event into the DB outbox, keyed by a mandatory idempotency key.

    MVR-05D: every row is written with the versioned binding/context envelope
    (:data:`app.outbox.producers.OUTBOX_ENVELOPE_VERSION`) — routing
    class, stable binding, captured producer context, and both idempotency
    keys — so no call site can write a legacy envelope. ``producer`` names the
    registered production call site; an unknown id fails loud, and a producer
    whose resolved binding contradicts its registered routing class is refused
    before insert. Every production call site passes it (architecture gate).

    ``idempotency_key`` is required (keyless calls are a ``TypeError`` at the
    signature level) and becomes the row ``id`` with ``ON CONFLICT (id) DO
    NOTHING``: duplicate emission with the same key yields exactly one row and
    returns ``""`` for the swallowed duplicate. Derive keys with
    :func:`derive_idempotency_key`.

    Registry coverage validation (KERNEL-08, #2770): when the event's topic has
    a registered schema (``schemas/events/<topic>.v<N>.schema.json``), the
    payload is validated against the topic's current version before the insert
    and ``meta.payload_schema`` is stamped with that ref (``current_schema_ref``,
    ``<topic>.v2`` for the seven closed kernel topics, #5704) so dispatch-time
    validation can distinguish registry-covered rows from pre-registry
    ("grandfathered") ones.

    ``payload_schema`` is only for re-emitting an existing row (the worker's
    transient retry): an explicit registered ``<topic>.v<N>`` validates and
    stamps that older version, and ``LEGACY_UNTAGGED_V0`` validates log-only and
    writes no tag, so a retry never upgrades a row to a stricter contract. Topics with
    no registered schema are written unchanged (unvalidated) — coverage over the
    live dispatch table is enforced by
    ``tests/events/test_topic_schema_registry.py::test_every_dispatched_topic_has_schema``,
    not by this write path.

    ``required_db`` is a caller-resolved durability requirement for a
    self-owned connection.  It prevents the explicit-memory best-effort
    shortcut from hiding connection failures.  A supplied ``conn`` remains
    authoritative and caller-owned regardless of ambient backend settings.
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError(f"write_outbox_event requires a non-empty idempotency_key, got {idempotency_key!r}")
    registered = require_registered_producer(producer) if producer is not None else None
    envelope = _coerce_event(event)
    resolved_binding_id = _resolve_outbox_vault_binding_id(vault_binding_id)
    routing_class = (
        ROUTING_GLOBAL if resolved_binding_id == OUTBOX_GLOBAL_BINDING_ID else ROUTING_VAULT_BOUND
    )
    if registered is not None and registered.routing not in ("inherited", routing_class):
        raise OutboxProducerRoutingError(
            f"outbox producer {registered.producer_id!r} is registered "
            f"{registered.routing!r} but resolved to {routing_class!r}"
        )
    binding_runtime = (
        resolve_scalar_binding_runtime(requested_binding_id=resolved_binding_id)
        if routing_class == ROUTING_VAULT_BOUND
        else None
    )
    emission_context = current_emission_context()
    if (
        routing_class == ROUTING_VAULT_BOUND
        and emission_context is not None
        and emission_context.target_binding_id != resolved_binding_id
    ):
        # A governed write window names exactly one target; an emission inside
        # it can never be routed to another vault binding.
        raise OutboxProducerRoutingError(
            "outbox emission binding does not match the governed write target"
        )
    scoped_key = derive_binding_scoped_idempotency_key(
        envelope.event_type,
        resolved_binding_id,
        idempotency_key,
    )
    envelope = envelope.model_copy(
        update={
            "meta": _binding_context_envelope_meta(
                envelope.meta,
                routing_class=routing_class,
                resolved_binding_id=resolved_binding_id,
                binding_runtime=binding_runtime,
                emission_context=emission_context,
                producer=producer,
                legacy_key=idempotency_key,
                scoped_key=scoped_key,
            )
        }
    )
    # Only this canonical writer may stamp the reserved internal guard. Never
    # inherit a producer-supplied value, including on unrelated topics.
    meta = dict(envelope.meta or {})
    meta.pop(SINGLETON_GUARD_META, None)
    if envelope.event_type in SINGLETON_EFFECT_TOPICS:
        meta[SINGLETON_GUARD_META] = SINGLETON_GUARD_VERSION
    envelope = envelope.model_copy(update={"meta": meta})
    if is_registered_topic(envelope.event_type):
        envelope = _validate_and_stamp_schema(envelope, payload_schema)
    elif payload_schema is not None:
        raise ValueError(
            f"payload_schema={payload_schema!r} given for unregistered topic {envelope.event_type!r}"
        )
    if conn is None and _self_owned_outbox_write_policy(
        backend=os.environ.get("STORE_BACKEND"),
        dsn_configured=_self_owned_database_is_named(),
        required_db=required_db,
    ) == "skip":
        # Outbox emission is best effort outside an explicitly configured
        # Postgres runtime.  ``""`` is the existing no-insert result (used for
        # a deduplicated event); only callers that request ``required_db`` may
        # treat a return from this function as evidence that the DB path ran.
        return ""
    conn, close = _use_conn(conn)
    stored = envelope.model_dump_json()
    created_at = envelope.created_at or datetime.now(timezone.utc)
    try:
        cur = _exec(
            conn,
            "insert into outbox (id, topic, payload, created_at, attempts, legacy_key, vault_binding_id) "
            "select %s, %s, %s::jsonb, %s, %s, %s, %s "
            "where not exists ("
            "select 1 from outbox existing where "
            "existing.id = %s or ("
            "existing.legacy_key = %s and ("
            "(existing.id = %s and existing.vault_binding_id = %s) or "
            "existing.vault_binding_id = %s"
            ")"
            ")"
            ") on conflict (id) do nothing returning id",
            (
                scoped_key,
                envelope.event_type,
                stored,
                created_at,
                0,
                idempotency_key,
                resolved_binding_id,
                scoped_key,
                idempotency_key,
                idempotency_key,
                resolved_binding_id,
                OUTBOX_QUARANTINE_BINDING_ID,
            ),
        )
        if hasattr(cur, "fetchone"):
            row = cur.fetchone()
            if row:
                return str(_row_value(row, 0, "id"))
        return ""
    finally:
        if close:
            conn.close()


# Canonical dead-letter audit topic. Mirrors OUTBOX_EVENT_DEAD_LETTERED in
# app/workers/outbox_worker.py; kept here so read-only health consumers do not
# import the worker module (services must not depend on workers).
OUTBOX_DEAD_LETTER_TOPIC = "outbox.event.dead_lettered"


def dead_letter_stats(conn: Any = None) -> dict[str, Any] | None:
    """Read-only dead-letter/backlog stats from the DB outbox, or None when unavailable.

    Returns ``{"dead_lettered_count": int, "oldest_undelivered_age_seconds": float}``.
    ``dead_lettered_count`` counts audit rows with the dead-letter topic;
    ``oldest_undelivered_age_seconds`` is the age of the oldest row still
    pending delivery (0.0 when the queue is empty). Detection only — this
    helper never mutates the outbox (KERNEL-12 read-only invariant).
    """
    try:
        conn, close = _use_conn(conn)
    except Exception:
        return None
    try:
        cur = _exec(
            conn,
            "select count(*) from outbox where topic = %s",
            (OUTBOX_DEAD_LETTER_TOPIC,),
        )
        row = cur.fetchone() if hasattr(cur, "fetchone") else None
        if row is None:
            return None
        dead_lettered = int(_row_value(row, 0))
        cur = _exec(
            conn,
            "select extract(epoch from (now() - min(created_at))) from outbox where delivered_at is null",
        )
        row = cur.fetchone() if hasattr(cur, "fetchone") else None
        oldest_value = _row_value(row, 0) if row else None
        oldest_age = float(oldest_value) if oldest_value is not None else 0.0
        return {
            "dead_lettered_count": dead_lettered,
            "oldest_undelivered_age_seconds": max(oldest_age, 0.0),
        }
    except Exception:
        return None
    finally:
        if close:
            try:
                conn.close()
            except Exception:
                pass


def count_outbox_events(conn: Any = None) -> int | None:
    """Return the total DB outbox row count, or None when the DB is unavailable."""
    try:
        conn, close = _use_conn(conn)
    except Exception:
        return None
    try:
        cur = _exec(conn, "select count(*) from outbox")
        if hasattr(cur, "fetchone"):
            row = cur.fetchone()
            return int(_row_value(row, 0)) if row else 0
        return None
    except Exception:
        return None
    finally:
        if close:
            try:
                conn.close()
            except Exception:
                pass


def insert_object_and_outbox(
    payload: Dict[str, Any],
    topic: str,
    trace_id: str | None = None,
    *,
    object_id: str | None = None,
    source: str | None = None,
    conn: Any = None,
    observation: str | None = None,
    required_db: bool = False,
    vault_binding_id: str | None = None,
    producer: str | None = None,
) -> str:
    """Helper som bygger ett Event och skickar det till outbox.

    Derives the mandatory idempotency key from ``(topic, object identity,
    content fingerprint [+ observation marker])`` (I-E1). The dedup scope is
    the SAME LOGICAL EMISSION (crash/retry of one observation), not all-time
    content recurrence: outbox rows are never purged, so a bare content key
    would swallow an A→B→A revert against the original A row while the
    object/file_state write still commits (``ON CONFLICT DO NOTHING`` is not
    an error) — silent projection divergence downstream.

    ``required_db`` is forwarded unchanged to :func:`write_outbox_event`;
    wrappers such as the watcher must resolve that policy before calling.

    ``observation`` is a per-observation marker mixed into the fingerprint
    (NOT into the event payload). It must re-derive identically on crash-retry
    of the same observation and change for each new observation — the observed
    file's stat mtime qualifies; emission-moment wall clock does not. Callers
    whose payload already embeds the observation (e.g. the watcher payload's
    ``mtime`` field) need not pass it. Suppressing no-op emissions (pure
    metadata touch) belongs to the upstream change detectors, not this key.
    """
    data = dict(payload or {})
    if object_id:
        data.setdefault("object_id", object_id)
    if trace_id:
        data.setdefault("trace_id", trace_id)
    data.setdefault("event", topic)
    fingerprint_source: Dict[str, Any] = dict(data)
    if "__observation__" in fingerprint_source:
        # Reserved name: a payload carrying this key would be silently clobbered
        # by the observation marker below, masking caller data — fail loud.
        raise ValueError("payload field '__observation__' is reserved for observation-scoped keys")
    if observation is not None:
        # Reserved fingerprint-only field: scopes the key to this observation
        # without leaking into the emitted payload.
        fingerprint_source["__observation__"] = observation
    fingerprint = payload_fingerprint(fingerprint_source)
    source_id = str(
        object_id
        or data.get("uuid")
        or data.get("object_id")
        or data.get("path")
        or data.get("relative_path")
        or fingerprint
    )
    key = derive_idempotency_key(topic, source_id, fingerprint)
    event = new_event(
        event_type=topic,
        payload=data,
        trace_id=trace_id,
        source=source,
        event_provenance=_configured_event_provenance(),
    )
    return write_outbox_event(
        event,
        conn=conn,
        idempotency_key=key,
        vault_binding_id=vault_binding_id,
        required_db=required_db,
        producer=producer,
    )


def _coerce_event_from_db(raw_payload: Any, topic: str) -> Event:
    if isinstance(raw_payload, Event):
        return raw_payload
    if isinstance(raw_payload, OutboxEvent):
        return _coerce_event(raw_payload)
    if isinstance(raw_payload, str):
        try:
            raw_payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            raw_payload = {"event": topic}
    if isinstance(raw_payload, dict) and "event_type" in raw_payload:
        return Event.model_validate(raw_payload)
    payload = dict(raw_payload or {}) if isinstance(raw_payload, dict) else {}
    event_type = payload.get("event") or topic
    trace_id = payload.get("trace_id")
    source = payload.get("agent")
    return new_event(
        event_type=event_type,
        payload=payload,
        trace_id=trace_id,
        source=source,
        event_provenance=_configured_event_provenance(),
    )


# MVR-05D: a current-binding row is dispatchable only with the complete
# versioned envelope. Mirrors :func:`binding_envelope_is_dispatchable`; rows
# that fail it stay pending and count toward ``blocked_pending_mvr06``.
_COMPLETE_ENVELOPE_SQL = (
    "payload #>> '{meta,outbox_envelope}' = %s "
    "and payload #>> '{meta,routing_class}' = %s "
    "and payload #>> '{meta,producer_context,kind}' in ("
    + ", ".join("%s" for _ in DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS)
    + ") "
    "and payload #>> '{meta,idempotency,binding_scoped_key}' = id::text "
    "and payload #>> '{meta,idempotency,legacy_key}' = legacy_key::text"
)
_COMPLETE_ENVELOPE_PARAMS: tuple[str, ...] = (
    OUTBOX_ENVELOPE_VERSION,
    ROUTING_VAULT_BOUND,
    *DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS,
)


def poll_outbox_one(
    conn: Any = None,
    handler: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    *,
    eligible_binding_ids: tuple[str, ...] | None = None,
    required_binding_stamp: Mapping[str, object] | None = None,
) -> Optional[Dict[str, Any]]:
    """
    Returnerar nästa odelivererade meddelande som dict, eller None.
    Om handler ges: handler(topic, payload) anropas, men dict returneras ändå.
    """
    conn, close = _use_conn(conn)
    try:
        if eligible_binding_ids is None:
            sql = (
                "select id, topic, payload, vault_binding_id from outbox "
                "where delivered_at is null and vault_binding_id <> %s "
            )
            params: tuple[object, ...] = (OUTBOX_QUARANTINE_BINDING_ID,)
        else:
            if not eligible_binding_ids:
                return None
            placeholders = ", ".join("%s" for _ in eligible_binding_ids)
            sql = (
                "select id, topic, payload, vault_binding_id from outbox "
                "where delivered_at is null and vault_binding_id <> %s "
                f"and vault_binding_id in ({placeholders}) "
            )
            params = (OUTBOX_QUARANTINE_BINDING_ID, *eligible_binding_ids)
            if required_binding_stamp is not None:
                binding_id = str(required_binding_stamp["vault_binding_id"])
                sql += (
                    "and (vault_binding_id in (%s, %s) or (vault_binding_id = %s "
                    "and payload #>> '{meta,vault_binding_id}' = %s "
                    "and payload #>> '{meta,binding_authority}' = %s "
                    "and payload #>> '{meta,binding_authorization_epoch}' = %s "
                    "and payload #>> '{meta,binding_revision}' = %s "
                    "and payload #>> '{meta,vault_root}' = %s "
                    f"and {_COMPLETE_ENVELOPE_SQL})) "
                )
                params = (
                    *params,
                    COMPATIBILITY_BINDING_ID,
                    OUTBOX_GLOBAL_BINDING_ID,
                    binding_id,
                    binding_id,
                    str(required_binding_stamp["binding_authority"]),
                    str(required_binding_stamp["binding_authorization_epoch"]),
                    str(required_binding_stamp["binding_revision"]),
                    str(required_binding_stamp["vault_root"]),
                    *_COMPLETE_ENVELOPE_PARAMS,
                )
        # Keep unresolved guarded rows visible without letting them starve
        # unrelated work. If only blocked rows remain, the worker reports refusal.
        topics = tuple(sorted(SINGLETON_EFFECT_TOPICS))
        placeholders = ", ".join("%s" for _ in topics)
        sql += (
            f"order by case when topic in ({placeholders}) and "
            "((attempts = 0 and payload #>> '{meta,legacy_singleton_effect_guard}' = %s) "
            "or (topic = %s and attempts > 0 and "
            "payload #>> '{meta,legacy_singleton_effect_guard}' = %s)) "
            "is not true then 1 else 0 end, created_at asc limit 1"
        )
        params = (*params, *topics, SINGLETON_GUARD_VERSION,
                  INDEX_SINGLETON_EFFECT_TOPIC, INDEX_PREFLIGHT_FAILED)
        cur = _exec(conn, sql, params)
        row = cur.fetchone()
        if not row:
            return None
        row_id = _row_value(row, 0, "id")
        row_topic = _row_value(row, 1, "topic")
        row_payload = _row_value(row, 2, "payload")
        row_binding_id = _row_value(row, 3, "vault_binding_id")
        event = _coerce_event_from_db(row_payload, row_topic)
        msg = {
            "id": str(row_id),
            "topic": event.event_type,
            "payload": dict(event.payload),
            "event": event,
            "vault_binding_id": str(row_binding_id),
        }
        if handler:
            try:
                handler(event.event_type, event.payload)
            except Exception:
                # Handler-fel får inte blocka polling i worker
                pass
        return msg
    finally:
        if close:
            conn.close()


def count_deferred_outbox_rows(
    *, required_binding_stamp: Mapping[str, object], conn: Any = None
) -> int:
    """Count stale current-binding rows left pending for the MVR-06 resolver."""

    binding_id = str(required_binding_stamp["vault_binding_id"])
    conn, close = _use_conn(conn)
    try:
        cur = _exec(
            conn,
            "select count(*) from outbox where delivered_at is null and ("
            "vault_binding_id in (%s, %s) or (vault_binding_id = %s and "
            "payload #>> '{meta,vault_binding_id}' = %s "
            "and payload #>> '{meta,binding_authority}' = %s "
            "and payload #>> '{meta,binding_authorization_epoch}' = %s "
            "and payload #>> '{meta,binding_revision}' = %s "
            "and payload #>> '{meta,vault_root}' = %s "
            f"and {_COMPLETE_ENVELOPE_SQL})) is not true",
            (
                COMPATIBILITY_BINDING_ID,
                OUTBOX_GLOBAL_BINDING_ID,
                binding_id,
                binding_id,
                str(required_binding_stamp["binding_authority"]),
                str(required_binding_stamp["binding_authorization_epoch"]),
                str(required_binding_stamp["binding_revision"]),
                str(required_binding_stamp["vault_root"]),
                *_COMPLETE_ENVELOPE_PARAMS,
            ),
        )
        row = cur.fetchone() if hasattr(cur, "fetchone") else None
        return int(_row_value(row, 0)) if row else 0
    finally:
        if close:
            conn.close()


def _advance_index_singleton_guard(conn: Any, message_id: str, state: str) -> int:
    """Advance only a provably pre-effect index row, under the row lock."""
    cur = _exec(
        conn,
        "update outbox set attempts = attempts + 1, "
        "payload = jsonb_set(payload, '{meta,legacy_singleton_effect_guard}', to_jsonb(%s::text), false) "
        "where id = %s and topic = %s and delivered_at is null and "
        "((attempts = 0 and payload #>> '{meta,legacy_singleton_effect_guard}' = %s) "
        "or (attempts > 0 and payload #>> '{meta,legacy_singleton_effect_guard}' = %s)) "
        "returning attempts",
        (state, message_id, INDEX_SINGLETON_EFFECT_TOPIC, SINGLETON_GUARD_VERSION, INDEX_PREFLIGHT_FAILED),
    )
    row = cur.fetchone()
    return int(_row_value(row, 0, "attempts")) if row else 0


def bump_index_preflight_attempts(conn: Any, message_id: str) -> int:
    """Count a proven pre-effect poison failure in the caller's transaction."""
    return _advance_index_singleton_guard(conn, message_id, INDEX_PREFLIGHT_FAILED)


def begin_singleton_effect_attempt(message_id: str, topic: str) -> bool:
    """Durably count the first guarded attempt before a legacy external effect.

    A single autocommit compare-and-set fences concurrent current workers.
    Index rows can have proven pre-effect failures. Any started effect or
    unrecognized history requires manual reconciliation.
    A failed or ambiguous commit never authorizes the caller to run the effect.
    This does not write MVR-06D claim or quarantine state.
    """
    if topic not in SINGLETON_EFFECT_TOPICS:
        raise ValueError("topic has no legacy singleton effect guard")
    conn = _open_conn()
    try:
        if topic == INDEX_SINGLETON_EFFECT_TOPIC:
            return bool(_advance_index_singleton_guard(conn, message_id, INDEX_EFFECT_STARTED))
        cur = _exec(
            conn,
            "update outbox set attempts = attempts + 1 "
            "where id = %s and topic = %s and delivered_at is null and attempts = 0 "
            "and payload #>> '{meta,legacy_singleton_effect_guard}' = %s returning attempts",
            (message_id, topic, SINGLETON_GUARD_VERSION),
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


def bump_outbox_attempts(*args, **kwargs) -> int:
    """Increment ``attempts`` for an undelivered row and return the new count.

    Supports the same calling conventions as :func:`ack_outbox`::

        bump_outbox_attempts(conn, msg_id)
        bump_outbox_attempts(msg_id)

    Returns the post-increment attempt count, or ``0`` when the row is missing or
    already delivered. This lets the worker bound retries on a poison row instead of
    crash-looping on it forever (head-of-line blocking).
    """
    if len(args) == 2:
        conn, msg_id = args
        close = False
    elif len(args) == 1:
        msg_id = args[0]
        conn, close = _use_conn(None)
    else:
        conn = kwargs.get("conn")
        msg_id = kwargs["msg_id"]
        conn, close = _use_conn(conn)

    try:
        cur = _exec(
            conn,
            "update outbox set attempts = attempts + 1 where id = %s and delivered_at is null returning attempts",
            (msg_id,),
        )
        if hasattr(cur, "fetchone"):
            row = cur.fetchone()
            if row:
                try:
                    return int(_row_value(row, 0, "attempts"))
                except (TypeError, ValueError):
                    return 0
        return 0
    finally:
        if close:
            conn.close()


def pending_transfer_rows(binding_id: str, *, include_compatibility: bool = False) -> list[dict[str, Any]]:
    """All unsettled source rows, including stale/quarantined envelope rows.

    An absent configured DB is distinct from an unavailable configured DB.
    The latter propagates rather than becoming an empty/drained queue.
    """
    if not _self_owned_database_is_named() and (os.getenv("STORE_BACKEND") or "").lower() != "pg":
        return []
    conn, close = _use_conn(None)
    try:
        ids = (binding_id, COMPATIBILITY_BINDING_ID) if include_compatibility else (binding_id,)
        placeholders = ", ".join("%s" for _ in ids)
        cur = _exec(conn,
            "select id, topic, payload, vault_binding_id from outbox where delivered_at is null "
            f"and (vault_binding_id in ({placeholders}) or payload #>> '{{meta,vault_binding_id}}' = %s)",
            (*ids, binding_id))
        return [{"id": str(_row_value(row, 0, "id")),
                 "topic": _row_value(row, 1, "topic"),
                 "payload": _row_value(row, 2, "payload"),
                 "vault_binding_id": _row_value(row, 3, "vault_binding_id")}
                for row in cur.fetchall()]
    finally:
        if close:
            conn.close()


def ack_outbox(*args, **kwargs) -> bool:
    """
    Stödjer:
      ack_outbox(conn, msg_id)
      ack_outbox(msg_id)
    """
    if len(args) == 2:
        conn, msg_id = args
        close = False
    elif len(args) == 1:
        msg_id = args[0]
        conn, close = _use_conn(None)
    else:
        conn = kwargs.get("conn")
        msg_id = kwargs["msg_id"]
        conn, close = _use_conn(conn)

    try:
        cur = _exec(
            conn,
            "update outbox set delivered_at = now() where id = %s and delivered_at is null returning 1",
            (msg_id,),
        )
        return bool(cur.fetchone())
    finally:
        if close:
            conn.close()


__all__ = [
    "EVENT_ID_FINGERPRINT",
    "binding_envelope_is_dispatchable",
    "OUTBOX_DEAD_LETTER_TOPIC",
    "OUTBOX_IDEMPOTENCY_NAMESPACE",
    "dead_letter_stats",
    "count_deferred_outbox_rows",
    "count_outbox_events",
    "derive_binding_scoped_idempotency_key",
    "derive_idempotency_key",
    "payload_fingerprint",
    "write_outbox_event",
    "insert_object_and_outbox",
    "open_outbox_txn_conn",
    "self_owned_write_would_skip",
    "poll_outbox_one",
    "ack_outbox",
    "bump_outbox_attempts",
    "bootstrap",
    "event_source_name",
    "event_payload_dict",
    "coerce_outbox_event",
    "serialize_outbox_record",
    "JsonlOutboxEventIdConflictError",
    "JsonlOutboxCorruptionError",
    "queue_configured",
    "jsonl_outbox_append_lock",
    "read_jsonl_outbox_records",
    "iter_jsonl_outbox_records",
    "loads_json_without_duplicate_keys",
    "append_jsonl_record",
    "append_jsonl_outbox_event",
    "pending_transfer_rows",
]
