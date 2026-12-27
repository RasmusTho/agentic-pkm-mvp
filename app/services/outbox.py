"""Compatibility facade for the owner-narrow outbox APIs.

New code must use :mod:`app.outbox.durable` and
:mod:`app.outbox.diagnostics`. The facade intentionally contains no delivery
policy; it keeps existing callers source-compatible while the migration is
completed in bounded slices.
"""

from contextlib import contextmanager
import os

from app.outbox import durable as _durable

# Explicit compatibility aliases for owner exports that are not local wrappers.
EVENT_ID_FINGERPRINT = _durable.EVENT_ID_FINGERPRINT
binding_envelope_is_dispatchable = _durable.binding_envelope_is_dispatchable
OUTBOX_DEAD_LETTER_TOPIC = _durable.OUTBOX_DEAD_LETTER_TOPIC
OUTBOX_IDEMPOTENCY_NAMESPACE = _durable.OUTBOX_IDEMPOTENCY_NAMESPACE
dead_letter_stats = _durable.dead_letter_stats
derive_binding_scoped_idempotency_key = _durable.derive_binding_scoped_idempotency_key
derive_idempotency_key = _durable.derive_idempotency_key
payload_fingerprint = _durable.payload_fingerprint
poll_outbox_one = _durable.poll_outbox_one
ack_outbox = _durable.ack_outbox
bump_outbox_attempts = _durable.bump_outbox_attempts
event_source_name = _durable.event_source_name
event_payload_dict = _durable.event_payload_dict
coerce_outbox_event = _durable.coerce_outbox_event
serialize_outbox_record = _durable.serialize_outbox_record
JsonlOutboxEventIdConflictError = _durable.JsonlOutboxEventIdConflictError
JsonlOutboxCorruptionError = _durable.JsonlOutboxCorruptionError
jsonl_outbox_append_lock = _durable.jsonl_outbox_append_lock
queue_configured = _durable.queue_configured

_ORIGINAL_DURABLE_LOADS_JSON = _durable.loads_json_without_duplicate_keys

_LEGACY_SYNC_NAMES = (
    "conn_rw",
    "ensure_schema",
    "resolve_scalar_binding_runtime",
    "_self_owned_outbox_write_policy",
    "_append_jsonl_outbox_event_unlocked",
    "is_registered_topic",
)
_LEGACY_BINDING_NAMES = (*_LEGACY_SYNC_NAMES, "loads_json_without_duplicate_keys")

# Private names are retained for existing diagnostics and fixture seams. They
# are aliases, not a second implementation.
conn_rw = _durable.conn_rw
ensure_schema = _durable.ensure_schema
resolve_scalar_binding_runtime = _durable.resolve_scalar_binding_runtime
_open_conn = _durable._open_conn
_use_conn = _durable._use_conn
_exec = _durable._exec
_row_value = _durable._row_value
_coerce_event_from_db = _durable._coerce_event_from_db
_self_owned_database_is_named = _durable._self_owned_database_is_named
_self_owned_outbox_write_policy = _durable._self_owned_outbox_write_policy
_append_jsonl_outbox_event_unlocked = _durable._append_jsonl_outbox_event_unlocked
_COMPLETE_ENVELOPE_SQL = _durable._COMPLETE_ENVELOPE_SQL
_COMPLETE_ENVELOPE_PARAMS = _durable._COMPLETE_ENVELOPE_PARAMS
is_registered_topic = _durable.is_registered_topic

_ORIGINAL_OPEN_CONN = None


def _sync_legacy_bindings() -> None:
    """Reflect legacy monkeypatch seams into the owner module before delegation."""

    for name in _LEGACY_SYNC_NAMES:
        setattr(_durable, name, globals()[name])
    legacy_decoder = globals()["loads_json_without_duplicate_keys"]
    setattr(
        _durable,
        "loads_json_without_duplicate_keys",
        legacy_decoder
        if legacy_decoder is not _ORIGINAL_LOADS_JSON_WRAPPER
        else _ORIGINAL_DURABLE_LOADS_JSON,
    )


@contextmanager
def _legacy_binding_scope():
    previous = {name: getattr(_durable, name) for name in _LEGACY_BINDING_NAMES}
    _sync_legacy_bindings()
    try:
        yield
    finally:
        for name, value in previous.items():
            setattr(_durable, name, value)


def _delegate(name: str, *args, **kwargs):
    with _legacy_binding_scope():
        return getattr(_durable, name)(*args, **kwargs)


def bootstrap(*args, **kwargs):
    return _delegate("bootstrap", *args, **kwargs)


def write_outbox_event(
    event,
    conn=None,
    *,
    idempotency_key: str,
    vault_binding_id: str | None = None,
    required_db: bool = False,
    payload_schema: str | None = None,
    producer: str | None = None,
) -> str:
    with _legacy_binding_scope():
        if conn is None and globals()["_open_conn"] is not _ORIGINAL_OPEN_CONN:
            if _durable._self_owned_outbox_write_policy(
                backend=os.environ.get("STORE_BACKEND"),
                dsn_configured=_durable._self_owned_database_is_named(),
                required_db=required_db,
            ) == "connect":
                conn = globals()["_open_conn"]()
        return _durable.write_outbox_event(
            event,
            conn,
            idempotency_key=idempotency_key,
            vault_binding_id=vault_binding_id,
            required_db=required_db,
            payload_schema=payload_schema,
            producer=producer,
        )


def insert_object_and_outbox(
    payload,
    topic,
    trace_id=None,
    *,
    object_id=None,
    source=None,
    conn=None,
    observation=None,
    required_db=False,
    vault_binding_id=None,
    producer=None,
):
    with _legacy_binding_scope():
        if conn is None and globals()["_open_conn"] is not _ORIGINAL_OPEN_CONN:
            if _durable._self_owned_outbox_write_policy(
                backend=os.environ.get("STORE_BACKEND"),
                dsn_configured=_durable._self_owned_database_is_named(),
                required_db=required_db,
            ) == "connect":
                conn = globals()["_open_conn"]()
        return _durable.insert_object_and_outbox(
            payload,
            topic,
            trace_id,
            object_id=object_id,
            source=source,
            conn=conn,
            observation=observation,
            required_db=required_db,
            vault_binding_id=vault_binding_id,
            producer=producer,
        )


def open_outbox_txn_conn(*args, **kwargs):
    return _delegate("open_outbox_txn_conn", *args, **kwargs)


def append_jsonl_record(*args, **kwargs):
    return _delegate("append_jsonl_record", *args, **kwargs)


def append_jsonl_outbox_event(*args, **kwargs):
    return _delegate("append_jsonl_outbox_event", *args, **kwargs)


def count_deferred_outbox_rows(*args, **kwargs):
    return _delegate("count_deferred_outbox_rows", *args, **kwargs)


def count_outbox_events(*args, **kwargs):
    return _delegate("count_outbox_events", *args, **kwargs)


def pending_transfer_rows(*args, **kwargs):
    return _delegate("pending_transfer_rows", *args, **kwargs)


def self_owned_write_would_skip(*, required_db: bool = False) -> bool:
    return _delegate("self_owned_write_would_skip", required_db=required_db)


def read_jsonl_outbox_records(*args, **kwargs):
    return _delegate("read_jsonl_outbox_records", *args, **kwargs)


def iter_jsonl_outbox_records(*args, **kwargs):
    with _legacy_binding_scope():
        yield from _durable.iter_jsonl_outbox_records(*args, **kwargs)


def loads_json_without_duplicate_keys(*args, **kwargs):
    return _ORIGINAL_DURABLE_LOADS_JSON(*args, **kwargs)


def _open_conn(*args, **kwargs):
    return _delegate("_open_conn", *args, **kwargs)


def _use_conn(*args, **kwargs):
    return _delegate("_use_conn", *args, **kwargs)


def _exec(*args, **kwargs):
    return _delegate("_exec", *args, **kwargs)


def _row_value(*args, **kwargs):
    return _delegate("_row_value", *args, **kwargs)


_ORIGINAL_OPEN_CONN = _open_conn
_ORIGINAL_LOADS_JSON_WRAPPER = loads_json_without_duplicate_keys

__all__ = list(
    dict.fromkeys(
        [
            *_durable.__all__,
            "count_deferred_outbox_rows",
            "count_outbox_events",
            "loads_json_without_duplicate_keys",
            "pending_transfer_rows",
        ]
    )
)
