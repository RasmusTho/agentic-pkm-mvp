"""The worker and embedding queue share failure policy and accept replaceable operations."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.cli.outbox_worker import production_outbox_handlers
from app.components.dispatch_failure import DispatchFailure, classify_dispatch_failure
from app.events.models import new_event
from app.indexer import consumer
from app.llm.embed_queue import EmbedDeadLetterError, embed_with_retry
from app.llm.fallback_orchestrator import embed_with_fallback
from app.outbox.events import INDEX_EMBEDDING_REQUESTED
from app.workers import outbox_worker as worker

pytestmark = pytest.mark.not_pg

_FORBIDDEN = {
    ("app.llm.embed_queue", "app.workers.outbox_worker"),
    ("app.workers.outbox_worker", "app.indexer.consumer"),
    ("app.workers.outbox_worker", "app.eval.failure_capture"),
}
_OBJECT_ID = "11111111-1111-1111-1111-111111111111"


def _forbidden_edges(graph):
    return {
        (source, target)
        for source, target in _FORBIDDEN
        if target in graph.find_modules_directly_imported_by(source)
    }


def _worker_tick_setup(monkeypatch, root):
    monkeypatch.setenv("VAULT_ROOT", str(root))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setattr(worker, "_resolve_worker_binding_runtime", lambda _root: None)
    monkeypatch.setattr(worker, "eligible_worker_bindings", lambda _runtime: None)
    monkeypatch.setattr(worker, "required_worker_binding_stamp", lambda _runtime: None)
    monkeypatch.setattr(worker, "worker_effect_window", lambda *a, **k: nullcontext())
    monkeypatch.setattr(worker, "open_outbox_txn_conn", lambda: None)
    monkeypatch.setattr(worker, "_use_db_outbox", lambda: False)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", lambda *_: True)
    events = []
    monkeypatch.setattr(worker, "ack_outbox", lambda row: events.append(("ack", row)) or True)
    monkeypatch.setattr(worker, "append_jsonl_outbox_event",
                        lambda *a, **k: events.append(("audit", a[1].payload["reason"])))
    return events


def _schema_message():
    payload = {}
    event = new_event(
        event_type=INDEX_EMBEDDING_REQUESTED,
        payload=payload,
        meta={"payload_schema": "index.embedding.requested.v1"},
    )
    return {"id": "schema-row", "topic": INDEX_EMBEDDING_REQUESTED,
            "payload": payload, "event": event}


def _tick(monkeypatch, root, message, handlers):
    monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)
    return worker.run_once(vault_root=root, handlers=handlers)


def test_dispatch_failure_policy_contract(tmp_path, monkeypatch):
    import grimp

    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    assert not _forbidden_edges(graph)
    graph.add_import(importer="app.llm.embed_queue", imported="app.workers.outbox_worker")
    assert _forbidden_edges(graph) == {("app.llm.embed_queue", "app.workers.outbox_worker")}

    root = tmp_path / "vault"
    root.mkdir()
    events = _worker_tick_setup(monkeypatch, root)
    from app.write_guard import DEFAULT_WRITE_GUARD
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    monkeypatch.setenv("EMBED_RETRY_MAX", "2")
    monkeypatch.setenv("EMBED_RETRY_BASE_BACKOFF_S", "0")
    monkeypatch.setenv("EMBED_RETRY_MAX_BACKOFF_S", "0")

    identity = SimpleNamespace(provider="synthetic", model="test", dim=2, normalize=False)
    attempts = []

    class Embedder:
        def embed_text(self, text):
            attempts.append(text)
            if len(attempts) == 1:
                raise ConnectionError("temporary")
            return [0.25, 0.75]

        def close(self):
            pass

    class Index:
        def upsert(self, **kwargs):
            events.append(("upsert", kwargs["object_id"], kwargs["embedding"]))

    obj = SimpleNamespace(uuid=_OBJECT_ID, kind="note", payload={"content": "synthetic"},
                          source_ref="Notes/synthetic.md")
    monkeypatch.setattr(consumer, "ObjectStore", lambda: SimpleNamespace(
        get_object=lambda _id, **k: obj))
    monkeypatch.setattr(consumer, "get_vector_index", Index)
    monkeypatch.setattr(consumer, "get_embeddings_client", lambda _intent: Embedder())
    monkeypatch.setattr(consumer, "get_embedding_identity", lambda **k: identity)
    monkeypatch.setattr(consumer, "ensure_index_primary_identity", lambda *a: None)
    monkeypatch.setattr(consumer.outbox_events, "emit_index_embedding_created",
                        lambda **k: events.append(("created", k["object_id"])))

    real = production_outbox_handlers()
    index_message = {"id": "index-row", "topic": INDEX_EMBEDDING_REQUESTED,
                     "payload": {"object_id": _OBJECT_ID, "trace_id": "trace"}}
    assert _tick(monkeypatch, root, index_message, real).state == "processed"
    assert attempts == ["synthetic", "synthetic"]
    assert events == [("upsert", UUID(_OBJECT_ID), [0.25, 0.75]),
                      ("created", UUID(_OBJECT_ID)), ("ack", "index-row")]
    events.clear()

    assert _tick(monkeypatch, root, _schema_message(), real).state == "processed"
    assert events == [("audit", "schema_violation"), ("ack", "schema-row")]
    drafts = list(root.rglob("*.md"))
    assert len(drafts) == 1
    assert "schema_violation" in drafts[0].read_text()
    events.clear()

    def substitute_index(event, *, before_effect):
        before_effect()
        events.append(("index", event))

    def substitute_draft(**kwargs):
        events.append(("draft", kwargs))

    substitute = replace(real, process_indexer_event=substitute_index,
                         draft_dead_letter_case=substitute_draft)
    assert _tick(monkeypatch, root, index_message, substitute).state == "processed"
    assert events == [
        ("index", {"event": INDEX_EMBEDDING_REQUESTED, "payload": index_message["payload"],
                   "trace_id": "trace"}),
        ("ack", "index-row"),
    ]
    events.clear()
    assert _tick(monkeypatch, root, _schema_message(), substitute).state == "processed"
    assert [event[0] for event in events] == ["audit", "draft", "ack"]
    assert events[1][1]["reason"] == "schema_violation"
    assert events[1][1]["vault_root"] == root
    assert events[2] == ("ack", "schema-row")


def _exercise_index_preflight_poison(tmp_path, monkeypatch):
    import sqlite3

    from app.components.llm.router import LLMRouteError
    from app.outbox import durable
    from app.outbox.dispatch_topics import (
        INDEX_EFFECT_STARTED, INDEX_PREFLIGHT_FAILED, SINGLETON_GUARD_VERSION,
    )
    from app.settings import ingestion
    from app.write_guard import DEFAULT_WRITE_GUARD

    root = tmp_path / "preflight"
    root.mkdir()
    db = root / "guard.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("create table outbox (id text, topic text, delivered_at text, attempts integer, stamp text)")
        conn.execute("insert into outbox values (?, ?, null, 0, ?)",
                     ("index-row", INDEX_EMBEDDING_REQUESTED, SINGLETON_GUARD_VERSION))

    class Connection:
        def __init__(self, autocommit=False):
            self.conn = sqlite3.connect(db, isolation_level=None if autocommit else "")

        def cursor(self):
            return self

        def execute(self, sql, params):
            sql = sql.replace(
                "payload = jsonb_set(payload, '{meta,legacy_singleton_effect_guard}', to_jsonb(%s::text), false)",
                "stamp = %s",
            ).replace("payload #>> '{meta,legacy_singleton_effect_guard}'", "stamp")
            self.result = self.conn.execute(sql.replace("%s", "?"), params)

        def fetchone(self):
            return self.result.fetchone()

        def commit(self):
            self.conn.commit()

        def rollback(self):
            self.conn.rollback()

        def close(self):
            self.conn.close()

    _worker_tick_setup(monkeypatch, root)
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    monkeypatch.setattr(worker, "bootstrap", lambda: None)
    monkeypatch.setattr(worker, "_ensure_logging_configured", lambda: None)
    monkeypatch.setattr(worker, "maybe_start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "_resolve_optional_vault_root", lambda *_: root)
    monkeypatch.setattr(worker, "_many_binding_supervisor", lambda: None)
    monkeypatch.setattr(worker, "require_upgrade_drained", lambda *_: None)
    monkeypatch.setattr(worker, "write_worker_heartbeat", lambda **_: None)
    monkeypatch.setattr(ingestion, "ingest_settings", lambda **_: None)
    monkeypatch.setattr(durable, "_open_conn", lambda: Connection(True))
    monkeypatch.setattr(worker, "open_outbox_txn_conn", Connection)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", durable.begin_singleton_effect_attempt)
    monkeypatch.setenv("WORKER_MAX_DISPATCH_ATTEMPTS", "2")
    message = {"id": "index-row", "topic": INDEX_EMBEDDING_REQUESTED,
               "payload": {"object_id": _OBJECT_ID}}
    monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)
    monkeypatch.setattr(consumer, "ObjectStore", lambda: SimpleNamespace(get_object=lambda *_a, **_k:
        SimpleNamespace(uuid=_OBJECT_ID, kind="note", payload={"content": "synthetic"}, source_ref="test")))
    monkeypatch.setattr(consumer, "get_vector_index", lambda: SimpleNamespace(upsert=lambda **_k: None))
    monkeypatch.setattr(consumer, "get_embedding_identity", lambda **_k:
        SimpleNamespace(provider="synthetic", model="test", dim=2, normalize=False))
    monkeypatch.setattr(consumer, "ensure_index_primary_identity", lambda *_: None)
    monkeypatch.setattr(consumer.outbox_events, "emit_index_embedding_created", lambda **_: None)
    monkeypatch.setattr(consumer, "get_embeddings_client", lambda *_: (_ for _ in ()).throw(
        LLMRouteError("synthetic invalid route")))
    audits = []
    monkeypatch.setattr(worker, "_dead_letter_outbox_message", lambda *a, **k: audits.append(k["attempts"]))

    def ack(*args):
        if len(args) == 1:
            raise OSError("ack lost")
        conn, row = args
        conn.conn.execute("update outbox set delivered_at='done' where id=?", (row,))
        return True

    monkeypatch.setattr(worker, "ack_outbox", ack)
    def row_state():
        with sqlite3.connect(db) as conn:
            return conn.execute("select attempts, stamp, delivered_at from outbox").fetchone()

    with pytest.raises(LLMRouteError):
        worker.run(interval=0, stop_after_ticks=1, handlers=production_outbox_handlers())
    assert row_state() == (1, INDEX_PREFLIGHT_FAILED, None)

    sends = []
    monkeypatch.setattr(consumer, "get_embeddings_client", lambda *_: SimpleNamespace(
        embed_text=lambda text: sends.append(text) or [0.25, 0.75], close=lambda: None))
    with pytest.raises(OSError, match="ack lost"):
        worker.run_once(vault_root=root, handlers=production_outbox_handlers())
    assert row_state() == (2, INDEX_EFFECT_STARTED, None)
    assert worker.run_once(vault_root=root, handlers=production_outbox_handlers()).state == "singleton_reconciliation_required"
    conn = Connection(True)
    try:
        assert durable.bump_index_preflight_attempts(conn, "index-row") == 0
    finally:
        conn.close()
    assert sends == ["synthetic"]

    # A permanent preflight failure still exhausts the existing poison budget.
    with sqlite3.connect(db) as conn:
        conn.execute("update outbox set attempts=0, stamp=?, delivered_at=null", (SINGLETON_GUARD_VERSION,))
    monkeypatch.setattr(consumer, "get_embeddings_client", lambda *_: (_ for _ in ()).throw(
        LLMRouteError("synthetic invalid route")))
    with pytest.raises(LLMRouteError):
        worker.run(interval=0, stop_after_ticks=1, handlers=production_outbox_handlers())
    worker.run(interval=0, stop_after_ticks=1, handlers=production_outbox_handlers())
    assert row_state() == (2, INDEX_PREFLIGHT_FAILED, "done")
    assert audits == [2] and sends == ["synthetic"]

    # Unknown or inconsistent history cannot be converted into a preflight failure.
    for attempts, stamp in ((0, None), (1, SINGLETON_GUARD_VERSION), (0, INDEX_PREFLIGHT_FAILED),
                            (1, INDEX_EFFECT_STARTED), (0, "forged")):
        with sqlite3.connect(db) as conn:
            conn.execute("update outbox set attempts=?, stamp=?, delivered_at=null", (attempts, stamp))
        conn = Connection(True)
        try:
            assert durable.bump_index_preflight_attempts(conn, "index-row") == 0
        finally:
            conn.close()
        assert not durable.begin_singleton_effect_attempt("index-row", INDEX_EMBEDDING_REQUESTED)
        assert row_state() == (attempts, stamp, None)


def test_dispatch_failure_policy_failure_boundary(tmp_path, monkeypatch):
    with monkeypatch.context() as preflight_patch:
        _exercise_index_preflight_poison(tmp_path, preflight_patch)
    _exercise_index_process_restart(tmp_path)
    with monkeypatch.context() as guard_patch:
        _exercise_index_recovery(tmp_path, guard_patch)
    root = tmp_path / "vault"
    root.mkdir()
    events = _worker_tick_setup(monkeypatch, root)
    real = production_outbox_handlers()

    sent = EmbedDeadLetterError("response lost", indeterminate=True)
    transient = ConnectionError("connection")
    # Both links and group members, including cycles, precede transient evidence.
    transient.__cause__ = ExceptionGroup("provider failures", [
        RuntimeError("other failure"),
        ExceptionGroup("nested", [sent]),
    ])
    transient.__context__ = RuntimeError("wrapper")
    transient.__context__.__context__ = sent
    sent.__cause__ = transient
    assert classify_dispatch_failure(transient) is DispatchFailure.INDETERMINATE
    assert classify_dispatch_failure(ConnectionError("offline")) is DispatchFailure.TRANSIENT
    assert classify_dispatch_failure(ValueError("invalid")) is DispatchFailure.PERMANENT

    calls = []

    def sent_request():
        calls.append("sent")
        raise transient

    monkeypatch.setenv("EMBED_RETRY_MAX", "4")
    with pytest.raises(EmbedDeadLetterError) as failure:
        embed_with_retry("synthetic", embed_callable=sent_request, _sleep=False)
    assert failure.value.indeterminate and calls == ["sent"]

    def no_fallback():
        pytest.fail("an uncertain primary request must not select a fallback")

    monkeypatch.setattr("app.llm.fallback_orchestrator.get_fallback_provider", no_fallback)
    with pytest.raises(EmbedDeadLetterError) as fallback_failure:
        embed_with_fallback(
            "synthetic", primary_identity=SimpleNamespace(dim=2),
            primary_embed_callable=sent_request,
        )
    assert fallback_failure.value.indeterminate and calls == ["sent", "sent"]

    def failing_index(_event, *, before_effect):
        before_effect()
        calls.append("worker-sent")
        raise transient

    index_message = {"id": "uncertain-row", "topic": INDEX_EMBEDDING_REQUESTED,
                     "payload": {"object_id": _OBJECT_ID}}
    handlers = replace(real, process_indexer_event=failing_index)
    with pytest.raises(ConnectionError):
        _tick(monkeypatch, root, index_message, handlers)
    assert calls == ["sent", "sent", "worker-sent"]
    assert events == []
    events.clear()

    def failing_draft(**_kwargs):
        calls.append("draft")
        raise OSError("draft unavailable")

    handlers = replace(real, draft_dead_letter_case=failing_draft)
    assert _tick(monkeypatch, root, _schema_message(), handlers).state == "processed"
    assert calls[-1] == "draft"
    assert events == [("audit", "schema_violation"), ("ack", "schema-row")]
    events.clear()

    # Missing index composition is a refusal before acknowledgement.
    with pytest.raises(worker.MissingWorkerHandler):
        _tick(monkeypatch, root, index_message, replace(real, process_indexer_event=None))
    assert events == []

    # The daemon uses the same policy and keeps the original audit and ack
    # even when evaluation fails. No retry of the sent effect is dispatched.
    from app.instance import background_supervisor
    from app.settings import ingestion

    monkeypatch.setattr(worker, "bootstrap", lambda: None)
    monkeypatch.setattr(worker, "_ensure_logging_configured", lambda: None)
    monkeypatch.setattr(worker, "maybe_start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "write_worker_heartbeat", lambda **k: None)
    monkeypatch.setattr(worker, "_many_binding_supervisor", lambda: None)
    monkeypatch.setattr(worker, "require_upgrade_drained", lambda *_a: None)
    monkeypatch.setattr(background_supervisor, "durable_background_root", lambda: (False, None))
    monkeypatch.setattr(ingestion, "ingest_settings", lambda **k: None)
    messages = [_schema_message()]
    monkeypatch.setattr(worker, "poll_outbox_one", lambda **k: messages.pop(0) if messages else None)
    calls.clear()
    handlers = replace(real, process_indexer_event=failing_index, draft_dead_letter_case=failing_draft)
    worker.run(interval=0, heartbeat_interval=9999, log_heartbeat_interval=None,
               stop_after_ticks=3, handlers=handlers)
    assert calls == ["draft"]
    assert events == [("audit", "schema_violation"), ("ack", "schema-row")]

    messages.append(index_message)
    events.clear()
    with pytest.raises(worker.MissingWorkerHandler):
        worker.run(interval=0, heartbeat_interval=9999, log_heartbeat_interval=None,
                   stop_after_ticks=2, handlers=replace(real, process_indexer_event=None))
    assert events == []


def _exercise_index_recovery(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from app.outbox import durable
    from app.outbox.dispatch_topics import SINGLETON_GUARD_VERSION, STORE_ATOMIC_DISPATCH_TOPICS
    from app.write_guard import DEFAULT_WRITE_GUARD

    assert INDEX_EMBEDDING_REQUESTED not in STORE_ATOMIC_DISPATCH_TOPICS
    root = tmp_path / "guard-vault"
    root.mkdir()
    _worker_tick_setup(monkeypatch, root)
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    monkeypatch.setenv("EMBED_RETRY_MAX", "2")
    monkeypatch.setenv("EMBED_RETRY_BASE_BACKOFF_S", "0")
    monkeypatch.setenv("EMBED_RETRY_MAX_BACKOFF_S", "0")
    state = {"attempts": 0, "stamp": SINGLETON_GUARD_VERSION, "failure": None}
    lock = Lock()

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql, params):
            assert "attempts = 0" in sql and "legacy_singleton_effect_guard" in sql
            target, row, topic, version, preflight = params
            assert (row, topic) == ("index-row", INDEX_EMBEDDING_REQUESTED)
            with lock:
                self.result = None
                if state["failure"] == "before":
                    raise OSError("guard unavailable")
                if ((state["attempts"] == 0 and state["stamp"] == version)
                    or (state["attempts"] > 0 and state["stamp"] == preflight)):
                    state["attempts"] += 1
                    state["stamp"] = target
                    if state["failure"] == "after":
                        raise OSError("guard response lost")
                    self.result = (state["attempts"],)

        def fetchone(self):
            return self.result

        def close(self):
            pass

    monkeypatch.setattr(durable, "_open_conn", Connection)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", durable.begin_singleton_effect_attempt)
    identity = SimpleNamespace(provider="synthetic", model="test", dim=2, normalize=False)
    obj = SimpleNamespace(uuid=_OBJECT_ID, kind="note", payload={"content": "synthetic"},
                          source_ref="Notes/synthetic.md")
    monkeypatch.setattr(consumer, "ObjectStore", lambda: SimpleNamespace(get_object=lambda *_a, **_k: obj))
    monkeypatch.setattr(consumer, "get_vector_index", lambda: SimpleNamespace(upsert=lambda **_k: None))
    monkeypatch.setattr(consumer, "get_embedding_identity", lambda **_k: identity)
    monkeypatch.setattr(consumer, "ensure_index_primary_identity", lambda *_a: None)
    emitted = []
    monkeypatch.setattr(consumer.outbox_events, "emit_index_embedding_failed", lambda **_k: emitted.append("failed"))
    monkeypatch.setattr(consumer.outbox_events, "emit_index_embedding_created", lambda **_k: emitted.append("created"))
    sends = []
    entered, finish = Event(), Event()
    mode = ["uncertain"]

    class Embedder:
        def embed_text(self, text):
            sends.append(text)
            if mode[0] == "uncertain":
                raise EmbedDeadLetterError("response lost", indeterminate=True)
            if mode[0] == "concurrent":
                entered.set()
                assert finish.wait(5)
            if mode[0] == "retry" and len(sends) == 1:
                raise ConnectionError("proven pre-dispatch refusal")
            return [0.25, 0.75]

        def close(self):
            pass

    monkeypatch.setattr(consumer, "get_embeddings_client", lambda *_a: Embedder())
    message = {"id": "index-row", "topic": INDEX_EMBEDDING_REQUESTED, "payload": {"object_id": _OBJECT_ID}}
    monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)
    handlers = production_outbox_handlers()

    def lost_ack(_row):
        raise OSError("ack response lost")

    monkeypatch.setattr(worker, "ack_outbox", lost_ack)
    with pytest.raises(OSError, match="ack response lost"):
        worker.run_once(vault_root=root, handlers=handlers)
    assert sends == ["synthetic"] and emitted == ["failed"] and state["attempts"] == 1
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    assert sends == ["synthetic"]

    # Historical rows and failed or ambiguous guard commits cannot send.
    for stamp, failure, expected in ((None, None, 0), (SINGLETON_GUARD_VERSION, "before", 0),
                                     (SINGLETON_GUARD_VERSION, "after", 1)):
        state.update(attempts=0, stamp=stamp, failure=failure)
        assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
        assert state["attempts"] == expected and sends == ["synthetic"]
    state.update(failure=None)
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"

    # A missing handler is refused before the durable attempt.
    state.update(attempts=0, stamp=SINGLETON_GUARD_VERSION)
    with pytest.raises(worker.MissingWorkerHandler):
        worker.run_once(vault_root=root, handlers=replace(handlers, process_indexer_event=None))
    assert state["attempts"] == 0

    # A competing worker cannot invoke the provider while the first is active.
    mode[0] = "concurrent"
    sends.clear()
    monkeypatch.setattr(worker, "ack_outbox", lambda _row: True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker.run_once, vault_root=root, handlers=handlers)
        assert entered.wait(5)
        try:
            second = pool.submit(worker.run_once, vault_root=root, handlers=handlers).result(timeout=5)
            assert second.state == "singleton_reconciliation_required"
        finally:
            finish.set()
        assert first.result(timeout=5).state == "processed"
    assert sends == ["synthetic"] and state["attempts"] == 1

    # Proven safe retries occur within the same guarded invocation.
    state.update(attempts=0, stamp=SINGLETON_GUARD_VERSION)
    sends.clear()
    mode[0] = "retry"
    assert worker.run_once(vault_root=root, handlers=handlers).state == "processed"
    assert sends == ["synthetic", "synthetic"] and state["attempts"] == 1


def _index_recovery_process(root):
    import sqlite3

    from contextlib import nullcontext

    from app.outbox import durable
    from app.stores import pg
    from app.write_guard import DEFAULT_WRITE_GUARD

    class Connection:
        def __init__(self):
            self.conn = sqlite3.connect(root / "guard.sqlite", isolation_level=None)

        def cursor(self):
            return self

        def execute(self, sql, params):
            assert "attempts = 0" in sql and "legacy_singleton_effect_guard" in sql
            sql = sql.replace(
                "payload = jsonb_set(payload, '{meta,legacy_singleton_effect_guard}', to_jsonb(%s::text), false)",
                "stamp = %s",
            )
            sql = sql.replace("payload #>> '{meta,legacy_singleton_effect_guard}'", "stamp")
            self.result = self.conn.execute(sql.replace("%s", "?"), params).fetchone()

        def fetchone(self):
            return self.result

        def close(self):
            self.conn.close()

    class Embedder:
        def embed_text(self, text):
            with (root / "sends.txt").open("a") as f:
                f.write(text + "\n")
            raise EmbedDeadLetterError("response lost", indeterminate=True)

        def close(self):
            pass

    with pytest.MonkeyPatch.context() as monkeypatch:
        _worker_tick_setup(monkeypatch, root)
        monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
        monkeypatch.setattr(durable, "_open_conn", Connection)
        monkeypatch.setattr(worker, "begin_singleton_effect_attempt", durable.begin_singleton_effect_attempt)
        def get_object(*_a, **_k):
            if (root / "lookup-fails").exists():
                raise ConnectionError("object store unavailable")
            return SimpleNamespace(uuid=_OBJECT_ID, kind="note", payload={"content": "synthetic"}, source_ref="test")

        monkeypatch.setattr(consumer, "ObjectStore", lambda: SimpleNamespace(get_object=get_object))
        index = object.__new__(pg.PgVectorIndex)
        index.vault_binding_id = "synthetic"

        class Cursor:
            def execute(self, *_a):
                pass

            def fetchone(self):
                return None

        def connect():
            if (root / "identity-fails").exists():
                raise ConnectionError("identity store unavailable")
            return nullcontext(SimpleNamespace(cursor=lambda: nullcontext(Cursor())))

        monkeypatch.setattr(pg, "_ensure_tables", lambda: None)
        monkeypatch.setattr(pg, "_connect", connect)
        monkeypatch.setattr(consumer, "get_vector_index", lambda: index)
        monkeypatch.setattr(consumer, "get_embedding_identity", lambda **_k:
            SimpleNamespace(provider="synthetic", model="test", dim=2, normalize=False))
        monkeypatch.setattr(consumer, "get_embeddings_client", lambda *_a: Embedder())
        monkeypatch.setattr(consumer.outbox_events, "emit_index_embedding_failed", lambda **_k: None)
        message = {"id": "index-row", "topic": INDEX_EMBEDDING_REQUESTED, "payload": {"object_id": _OBJECT_ID}}
        monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)

        def lost_ack(_row):
            raise OSError("ack response lost")

        monkeypatch.setattr(worker, "ack_outbox", lost_ack)
        try:
            return worker.run_once(vault_root=root, handlers=production_outbox_handlers()).state
        except OSError as exc:
            if isinstance(exc, ConnectionError) and (root / "identity-fails").exists():
                return "identity_failed"
            assert str(exc) == "ack response lost"
            return "ack_lost"
        except RuntimeError as exc:
            if isinstance(exc, ConnectionError) and (root / "identity-fails").exists():
                return "identity_failed"
            assert isinstance(exc.__cause__, ConnectionError)
            return "lookup_failed"


def _exercise_index_process_restart(tmp_path):
    import sqlite3
    import subprocess
    import sys

    root = tmp_path / "restart"
    root.mkdir()
    with sqlite3.connect(root / "guard.sqlite") as conn:
        conn.execute("create table outbox (id text, topic text, delivered_at text, attempts integer, stamp text)")
        conn.execute("insert into outbox values (?, ?, null, 0, ?)",
                     ("index-row", INDEX_EMBEDDING_REQUESTED, "attempt-v1"))
    code = ("from pathlib import Path; import sys; "
            "from tests.architecture.test_dispatch_failure_policy import _index_recovery_process; "
            "print(_index_recovery_process(Path(sys.argv[1])))")
    def run_process():
        return subprocess.run([sys.executable, "-c", code, str(root)], check=True,
                              capture_output=True, text=True).stdout.strip()

    (root / "lookup-fails").touch()
    assert run_process() == "lookup_failed"
    with sqlite3.connect(root / "guard.sqlite") as conn:
        assert conn.execute("select attempts from outbox").fetchone() == (0,)
    assert not (root / "sends.txt").exists()
    (root / "lookup-fails").unlink()
    (root / "identity-fails").touch()
    assert run_process() == "identity_failed"
    with sqlite3.connect(root / "guard.sqlite") as conn:
        assert conn.execute("select attempts from outbox").fetchone() == (0,)
    assert not (root / "sends.txt").exists()
    (root / "identity-fails").unlink()
    assert [run_process(), run_process()] == ["ack_lost", "singleton_reconciliation_required"]
    assert (root / "sends.txt").read_text().splitlines() == ["synthetic"]
    with sqlite3.connect(root / "guard.sqlite") as conn:
        assert conn.execute("select attempts from outbox").fetchone() == (1,)
