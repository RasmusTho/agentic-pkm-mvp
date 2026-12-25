"""The worker and embedding queue share failure policy and accept replaceable operations."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import grimp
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

    def substitute_index(event):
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


def test_dispatch_failure_policy_failure_boundary(tmp_path, monkeypatch):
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

    def failing_index(_event):
        calls.append("worker-sent")
        raise transient

    index_message = {"id": "uncertain-row", "topic": INDEX_EMBEDDING_REQUESTED,
                     "payload": {"object_id": _OBJECT_ID}}
    handlers = replace(real, process_indexer_event=failing_index)
    assert _tick(monkeypatch, root, index_message, handlers).state == "processed"
    assert calls == ["sent", "sent", "worker-sent"]
    assert events == [("audit", "dispatch_indeterminate"), ("ack", "uncertain-row")]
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
    messages = [index_message, _schema_message()]
    monkeypatch.setattr(worker, "poll_outbox_one", lambda **k: messages.pop(0) if messages else None)
    calls.clear()
    handlers = replace(real, process_indexer_event=failing_index, draft_dead_letter_case=failing_draft)
    worker.run(interval=0, heartbeat_interval=9999, log_heartbeat_interval=None,
               stop_after_ticks=3, handlers=handlers)
    assert calls == ["worker-sent", "draft"]
    assert events == [
        ("audit", "dispatch_indeterminate"), ("ack", "uncertain-row"),
        ("audit", "schema_violation"), ("ack", "schema-row"),
    ]

    messages.append(index_message)
    events.clear()
    with pytest.raises(worker.MissingWorkerHandler):
        worker.run(interval=0, heartbeat_interval=9999, log_heartbeat_interval=None,
                   stop_after_ticks=2, handlers=replace(real, process_indexer_event=None))
    assert events == []
