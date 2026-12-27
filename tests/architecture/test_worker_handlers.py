"""The worker dispatches supplied feature operations under its own effect and ack gates."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.cli.outbox_worker import production_outbox_handlers
from app.events.types import (
    KNOWLEDGE_ACQUISITION_STAGE_COMPLETED,
    PANEL_SCAN_REQUESTED,
    PROMOTE_INTENT_CREATED,
)
from app.workers import outbox_worker as worker

pytestmark = pytest.mark.not_pg


def test_worker_handlers_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import grimp
    from app.agents.panel_agent import execution
    from app.promotion import consumer
    from scripts.package_registry import load_registry, violated_rule

    production = production_outbox_handlers()
    assert production.refresh_panel is execution.refresh_panel_note_object
    assert production.execute_panel is execution.run_panel_note_execution
    assert production.consume_promotion is consumer.consume_promotion_intent_payload
    targets = (
        "app.agents.panel_agent.execution",
        "app.promotion.consumer",
        "app.episode_debrief.synthesis",
    )
    graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    assert not set(targets) & graph.find_modules_directly_imported_by("app.workers.outbox_worker")

    # Exercise the same detector on all three import spellings in an isolated package.
    fixture = tmp_path / "import-probe"
    for package in ("app", "app/workers", "app/workers/nested", "app/agents",
                    "app/agents/panel_agent", "app/promotion", "app/episode_debrief"):
        directory = fixture / package
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").write_text("", encoding="utf-8")
    for module in ("app/agents/panel_agent/execution.py", "app/promotion/consumer.py",
                   "app/episode_debrief/synthesis.py"):
        (fixture / module).write_text("", encoding="utf-8")
    for module, source in (
        ("app/workers/qualified.py", "import app.agents.panel_agent.execution"),
        ("app/workers/fromlist.py", "from app.promotion import consumer"),
        ("app/workers/nested/relative.py", "from ...episode_debrief import synthesis"),
    ):
        (fixture / module).write_text(source + "\n", encoding="utf-8")
    probe = """
import grimp, json
graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
print(json.dumps(sorted((source, target)
    for source in ("app.workers.qualified", "app.workers.fromlist", "app.workers.nested.relative")
    for target in graph.find_modules_directly_imported_by(source)
    if target in ("app.agents.panel_agent.execution", "app.promotion.consumer", "app.episode_debrief.synthesis"))))
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", probe], cwd=fixture, env=env,
                            capture_output=True, text=True, check=True)
    edges = {tuple(edge) for edge in json.loads(result.stdout)}
    assert edges == {
        ("app.workers.qualified", targets[0]),
        ("app.workers.fromlist", targets[1]),
        ("app.workers.nested.relative", targets[2]),
    }
    registry = load_registry()
    assert {(source, target): violated_rule(registry, source, target) for source, target in edges} == {
        ("app.workers.qualified", targets[0]): "execution-forward-only",
        ("app.workers.fromlist", targets[1]): None,
        ("app.workers.nested.relative", targets[2]): "execution-forward-only",
    }

    # Run real production providers against synthetic filesystem, store and
    # outbox adapters, then independently implement the same operation surface.
    from dataclasses import replace
    from tests.workers.test_handler_idempotency_harness import (
        _setup_debrief_trigger_created, _setup_panel_scan_requested,
        _setup_promote_intent_created,
    )
    from app.promotion.consumer import reset_promotion_dedup_store
    from app.stores import reset_store_backends
    from app.objects import _MEMORY_STORE
    from app.write_guard import DEFAULT_WRITE_GUARD

    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.setenv("VAULT_ROOT", str(root))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    _MEMORY_STORE.clear()
    reset_store_backends()
    reset_promotion_dedup_store()
    fixtures = (
        (PANEL_SCAN_REQUESTED, _setup_panel_scan_requested(root, monkeypatch).payload),
        (PROMOTE_INTENT_CREATED, _setup_promote_intent_created(root, monkeypatch).payload),
        ("debrief.trigger.created", _setup_debrief_trigger_created(root, monkeypatch).payload),
    )
    calls: list[object] = []
    real = production_outbox_handlers()

    def trace(name, operation):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            return operation(*args, **kwargs)
        return call

    observed = replace(
        real,
        refresh_panel=trace("refresh", real.refresh_panel),
        execute_panel=trace("execute", real.execute_panel),
        consume_promotion=trace("promote", real.consume_promotion),
        synthesize_debrief=trace("debrief", real.synthesize_debrief),
    )

    def refresh(*args, **kwargs):
        calls.append(("refresh", args, kwargs))

    def execute(*args, **kwargs):
        calls.append(("execute", args, kwargs))
        return SimpleNamespace(emitted_count=0)

    def promote(*args, **kwargs):
        calls.append(("promote", args, kwargs))
        return {"applied": 1}

    def debrief(*args, **kwargs):
        calls.append(("debrief", args, kwargs))

    substitute = worker.WorkerHandlers(refresh, execute, promote, debrief)
    monkeypatch.setattr(worker, "_resolve_worker_binding_runtime", lambda _root: None)
    monkeypatch.setattr(worker, "_use_db_outbox", lambda: False)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", lambda *a: True)

    @contextmanager
    def window(message, *, runtime):
        calls.append(("enter", message["topic"]))
        yield
        calls.append(("exit", message["topic"]))

    monkeypatch.setattr(worker, "worker_effect_window", window)
    monkeypatch.setattr(worker, "ack_outbox", lambda row: calls.append(("ack", row)) or True)
    results = []
    for handlers in (observed, substitute):
        calls.clear()
        for topic, payload in fixtures:
            message = {"id": topic, "topic": topic, "payload": payload}
            monkeypatch.setattr(worker, "poll_outbox_one", lambda message=message: message)
            result = worker.run_once(vault_root=root, handlers=handlers)
            assert result.state == "processed" and result.processed == 1
        results.append(list(calls))
    assert results[0] == results[1]
    assert [item[0] for item in results[0]] == [
        "enter", "refresh", "execute", "ack", "exit",
        "enter", "promote", "ack", "exit",
        "enter", "debrief", "ack", "exit",
    ]
    assert list((root / "_system/episode-debriefs").glob("*.md"))
    assert _MEMORY_STORE
    _MEMORY_STORE.clear()
    reset_store_backends()
    reset_promotion_dedup_store()

    # Store-atomic effects remain on the worker's fenced connection.
    atomic = []
    monkeypatch.setattr(worker, "handle_knowledge_acquisition_stage_completed",
                        lambda payload, **kwargs: atomic.append((payload, kwargs)))
    conn = object()
    worker.dispatch_store_atomic_effect(
        KNOWLEDGE_ACQUISITION_STAGE_COMPLETED, {}, conn=conn, trace_id="trace",
        source_vault_binding_id="binding", message={},
    )
    assert atomic == [({}, {"trace_id": "trace", "source_vault_binding_id": "binding", "conn": conn})]


def test_worker_handlers_failure_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.episode_debrief import synthesis
    from app.outbox import claims

    root = tmp_path / "vault"
    root.mkdir()
    message = {"id": "row", "topic": "debrief.trigger.created", "payload": {"trace_id": "trace"}}
    acked = []
    monkeypatch.setattr(worker, "_resolve_worker_binding_runtime", lambda _root: None)
    monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)
    monkeypatch.setattr(worker, "ack_outbox", acked.append)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", lambda *a: True)
    monkeypatch.setattr(worker, "worker_effect_window", lambda *a, **k: _window())
    with pytest.raises(worker.MissingWorkerHandler):
        worker.run_once(vault_root=root)
    assert not acked

    monkeypatch.setattr(synthesis, "synthesize_debrief",
                        lambda *a, **k: {"status": "blocked", "reasons": ["authority"]})
    handlers = production_outbox_handlers()
    with pytest.raises(synthesis.DebriefSynthesisError, match="blocked: authority"):
        worker.run_once(vault_root=root, handlers=handlers)
    assert not acked

    @contextmanager
    def stale(*args, **kwargs):
        raise OutboxBindingDeferred("stale binding")
        yield

    from app.workers.outbox_binding_gate import OutboxBindingDeferred
    monkeypatch.setattr(worker, "worker_effect_window", stale)
    with pytest.raises(OutboxBindingDeferred):
        worker.run_once(vault_root=root, handlers=handlers)
    assert not acked

    # A non-atomic effect may have happened even if its response was lost.
    # The real drain path must persist reconciliation and never acknowledge or release it.
    monkeypatch.setattr(worker, "worker_effect_window", lambda *a, **k: _window())
    events = []
    claim = SimpleNamespace(
        topic=message["topic"], payload=message["payload"], event=None, token=1,
        row_id="row", vault_binding_id="binding", attempts=0,
        recovered_effect_pending=False, message=lambda: message,
    )
    conn = SimpleNamespace(close=lambda: None)
    txn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("app.outbox.durable._open_conn", lambda: conn)
    monkeypatch.setattr("app.outbox.durable.open_outbox_txn_conn", lambda: txn)
    monkeypatch.setattr(claims, "claim_next", lambda *a, **k: claim)
    monkeypatch.setattr(claims, "mark_effect_pending", lambda *a, **k: claim)
    monkeypatch.setattr(claims, "mark_reconciliation_required",
                        lambda *a, **k: events.append("reconciliation") or True)
    def release(_conn, _claim, *, failed):
        claim.attempts += int(failed)
        events.append(("release", failed))

    monkeypatch.setattr(claims, "release_claim", release)
    monkeypatch.setattr(claims, "ack_claim", lambda *a, **k: events.append("ack"))
    monkeypatch.setattr(claims, "quarantine_claim", lambda *a, **k: events.append("quarantine"))

    @contextmanager
    def fenced(*args, **kwargs):
        yield txn

    monkeypatch.setattr(claims, "fenced_effect", fenced)

    def uncertain(*args, **kwargs):
        events.append("effect")
        raise TimeoutError("response lost after write")

    with pytest.raises(TimeoutError, match="response lost"):
        worker._drain_one_under_claims(
            None, "binding", ("binding",), vault_root=root,
            handlers=worker.WorkerHandlers(synthesize_debrief=uncertain),
        )
    assert events == ["effect", "reconciliation"]

    # Missing configuration is a preflight refusal. It cannot consume the
    # durable first-effect attempt or quarantine a row that was never run.
    events.clear()
    with pytest.raises(worker.MissingWorkerHandler):
        worker._drain_one_under_claims(None, "binding", ("binding",), vault_root=root, handlers=None)
    assert events == [("release", False)] and claim.attempts == 0

    def begin(_row, _topic):
        if claim.attempts:
            return False
        claim.attempts += 1
        return True

    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", begin)
    events.clear()
    assert worker._drain_one_under_claims(
        None, "binding", ("binding",), vault_root=root,
        handlers=worker.WorkerHandlers(synthesize_debrief=lambda *a, **k: events.append("effect")),
    ) == "processed"
    assert events == ["effect", "ack"] and claim.attempts == 1

    events.clear()
    claim.attempts = worker._resolve_max_dispatch_attempts() - 1
    with pytest.raises(worker.MissingWorkerHandler):
        worker._drain_one_under_claims(None, "binding", ("binding",), vault_root=root, handlers=None)
    assert events == [("release", False)]
    assert claim.attempts == worker._resolve_max_dispatch_attempts() - 1
    claim.attempts = 0

    # A recovered external effect with no receipt cannot be dispatched again.
    events.clear()
    claim.recovered_effect_pending = True
    claim.effect_outcome = None
    with pytest.raises(worker.OutboxDrainBlocked, match="reconciliation"):
        worker._drain_one_under_claims(
            None, "binding", ("binding",), vault_root=root,
            handlers=worker.WorkerHandlers(synthesize_debrief=uncertain),
        )
    assert events == ["reconciliation"]
    claim.recovered_effect_pending = False

    # A competing owner invalidates the token before the handler can run.
    events.clear()

    @contextmanager
    def superseded(*args, **kwargs):
        raise claims.StaleClaimToken("superseded")
        yield

    monkeypatch.setattr(claims, "fenced_effect", superseded)
    assert worker._drain_one_under_claims(
        None, "binding", ("binding",), vault_root=root,
        handlers=worker.WorkerHandlers(synthesize_debrief=uncertain),
    ) == "stale_claim_rejected"
    assert events == []

    _exercise_durable_singleton_guard(tmp_path, monkeypatch)


def _exercise_durable_singleton_guard(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from app.outbox import durable
    from app.promotion import consumer
    from app.objects import _MEMORY_STORE
    from app.stores import reset_store_backends
    from app.write_guard import DEFAULT_WRITE_GUARD
    from tests.workers.test_handler_idempotency_harness import _setup_promote_intent_created

    root = tmp_path / "guard-vault"
    root.mkdir()
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("VAULT_ROOT", str(root))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "healthy"})
    _MEMORY_STORE.clear()
    reset_store_backends()
    consumer.reset_promotion_dedup_store()
    payload = _setup_promote_intent_created(root, monkeypatch).payload
    message = {"id": "row", "topic": PROMOTE_INTENT_CREATED, "payload": payload}
    state = {"attempts": 0, "stamp": "attempt-v1", "delivered": False, "failure": None}
    lock = Lock()

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql, params):
            assert "attempts = attempts + 1" in sql and "attempts = 0" in sql
            assert "legacy_singleton_effect_guard" in sql
            row_id, topic, version = params
            assert (row_id, topic) == ("row", PROMOTE_INTENT_CREATED)
            with lock:
                self.row = None
                if state["failure"] == "before":
                    raise OSError("guard unavailable before commit")
                if state["failure"] == "after":
                    state["attempts"] = 1
                    raise OSError("guard commit response lost")
                if state["attempts"] == 0 and not state["delivered"] and state["stamp"] == version:
                    state["attempts"] = 1
                    self.row = (1,)

        def fetchone(self):
            return self.row

        def close(self):
            pass

    monkeypatch.setattr(durable, "_open_conn", Connection)
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", durable.begin_singleton_effect_attempt)
    monkeypatch.setattr(worker, "_resolve_worker_binding_runtime", lambda _root: None)
    monkeypatch.setattr(worker, "poll_outbox_one", lambda: message)
    monkeypatch.setattr(worker, "worker_effect_window", lambda *a, **k: _window())
    monkeypatch.setattr(worker, "ack_outbox", lambda *_: pytest.fail("uncertain effect was acknowledged"))
    dead_letter_and_ack = worker._dead_letter_and_ack
    monkeypatch.setattr(worker, "_dead_letter_and_ack", lambda *a, **k: pytest.fail("uncertain effect was dropped"))
    entered, finish = Event(), Event()
    emitted = []

    def lost_response(*args):
        emitted.append(args[0])
        entered.set()
        assert finish.wait(5)
        raise TimeoutError("promotion receipt response lost")

    monkeypatch.setattr(consumer, "_emit_db_event", lost_response)
    handlers = production_outbox_handlers()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker.run_once, vault_root=root, handlers=handlers)
        assert entered.wait(5)
        competing = pool.submit(worker.run_once, vault_root=root, handlers=handlers).result(timeout=5)
        assert competing.state == "singleton_reconciliation_required" and competing.processed == 0
        finish.set()
        with pytest.raises(TimeoutError, match="response lost"):
            first.result(timeout=5)
    assert state["attempts"] == 1 and len(emitted) == 1
    assert _MEMORY_STORE
    note = Path(payload["note"]["path"])
    after = note.read_bytes()
    store_after = repr(_MEMORY_STORE)
    # Even if the existing dead-letter transaction fails to commit, the
    # independently committed guard remains. Exercise the real transaction wrapper.
    @contextmanager
    def failed_transaction():
        yield
        raise OSError("quarantine commit failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(worker, "_dead_letter_and_ack", dead_letter_and_ack)
        scoped.setattr(worker, "open_outbox_txn_conn", lambda: SimpleNamespace(
            transaction=failed_transaction, close=lambda: None))
        scoped.setattr(worker, "_dead_letter_outbox_message", lambda *a, **k: None)
        scoped.setattr(worker, "ack_outbox", lambda *a, **k: True)
        with pytest.raises(OSError, match="quarantine commit failed"):
            worker._dead_letter_and_ack("row", topic=PROMOTE_INTENT_CREATED,
                payload=payload, reason="uncertain", attempts=1, trace_id=None, error="lost")
    for restart in (False, True):
        if restart:
            consumer.reset_promotion_dedup_store()
        result = worker.run_once(vault_root=root, handlers=handlers)
        assert result.state == "singleton_reconciliation_required" and result.processed == 0
        assert note.read_bytes() == after and repr(_MEMORY_STORE) == store_after
        assert len(emitted) == 1

    # Legacy rows with no writer stamp remain blocked even at attempts=0.
    state.update(attempts=0, stamp=None)
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    assert state["attempts"] == 0 and len(emitted) == 1

    # A failed guard commit is safe to retry only when it actually did not
    # commit. An ambiguous commit remains blocked even if the caller got an error.
    state.update(attempts=0, stamp="attempt-v1", failure="before")
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    assert state["attempts"] == 0 and len(emitted) == 1
    state["failure"] = "after"
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    state["failure"] = None
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    assert state["attempts"] == 1 and len(emitted) == 1

    # A pre-commit failure can be retried safely after the writer recovers.
    state.update(attempts=0, failure="before")
    assert worker.run_once(vault_root=root, handlers=handlers).state == "singleton_reconciliation_required"
    state["failure"] = None
    calls = []
    safe = worker.WorkerHandlers(consume_promotion=lambda *a, **k: calls.append("effect"))
    with monkeypatch.context() as scoped:
        scoped.setattr(worker, "ack_outbox", lambda row: state.update(delivered=True) or True)
        result = worker.run_once(vault_root=root, handlers=safe)
    assert result.state == "processed" and state["delivered"] and calls == ["effect"]
    _MEMORY_STORE.clear()
    reset_store_backends()
    consumer.reset_promotion_dedup_store()


def test_singleton_writer_owns_reserved_metadata(monkeypatch):
    from app.events.models import new_event
    from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
    from app.outbox import durable
    from app.outbox.dispatch_topics import SINGLETON_GUARD_META, SINGLETON_GUARD_VERSION

    monkeypatch.setattr(durable, "_resolve_outbox_vault_binding_id", lambda _: COMPATIBILITY_BINDING_ID)
    monkeypatch.setattr(durable, "resolve_scalar_binding_runtime", lambda **_: None)
    monkeypatch.setattr(durable, "current_emission_context", lambda: None)
    written = []

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql, params):
            assert "insert into outbox" in sql
            written.append(json.loads(params[2]))

        def fetchone(self):
            return ("row",)

    for topic in (PROMOTE_INTENT_CREATED, "index.embedding.requested", "other.topic"):
        event = new_event(event_type=topic, payload={"object_id": "synthetic"} if topic == "index.embedding.requested" else {},
                          meta={SINGLETON_GUARD_META: "forged"})
        durable.write_outbox_event(event, Connection(), idempotency_key="00000000-0000-0000-0000-000000000001",
                                   payload_schema=durable.LEGACY_UNTAGGED_V0 if topic == PROMOTE_INTENT_CREATED else None)
        assert event.meta[SINGLETON_GUARD_META] == "forged"
    assert written[0]["meta"][SINGLETON_GUARD_META] == SINGLETON_GUARD_VERSION
    assert written[1]["meta"][SINGLETON_GUARD_META] == SINGLETON_GUARD_VERSION
    assert SINGLETON_GUARD_META not in written[2]["meta"]


@contextmanager
def _window():
    yield


def test_index_drain_admits_only_at_effect_boundary(monkeypatch, tmp_path):
    from app.outbox import claims, durable

    events = []
    claim = SimpleNamespace(topic="index.embedding.requested", vault_binding_id="binding", token=1, row_id="row")
    message = {"id": "row", "topic": claim.topic, "payload": {"object_id": "11111111-1111-1111-1111-111111111111"}}
    monkeypatch.setattr(worker, "begin_singleton_effect_attempt", lambda *_: events.append("guard") or True)
    monkeypatch.setattr(claims, "mark_effect_pending", lambda _conn, current, _desc: events.append("pending") or current)
    monkeypatch.setattr(claims, "release_claim", lambda *_a, **_k: events.append("release"))
    monkeypatch.setattr(claims, "mark_reconciliation_required", lambda *_a, **_k: events.append("reconcile"))
    monkeypatch.setattr(claims, "ack_claim", lambda *_a, **_k: events.append("ack"))
    monkeypatch.setattr(durable, "open_outbox_txn_conn", lambda: SimpleNamespace(close=lambda: events.append("close")))

    @contextmanager
    def fenced(*_a, **_k):
        events.append("fence")
        try:
            yield None
        except BaseException:
            events.append("rollback")
            raise
        else:
            events.append("commit")

    monkeypatch.setattr(claims, "fenced_effect", fenced)
    mode = ["read-fails"]

    def process(_event, *, before_effect):
        events.append("read")
        if mode[0] == "read-fails":
            raise ConnectionError("read failed")
        before_effect()
        events.append("send")
        if mode[0] == "send-fails":
            raise TimeoutError("response lost")

    def drain():
        return worker._drain_index_effect(object(), claim, message, message["payload"], "trace", tmp_path,
                                         worker.WorkerHandlers(process_indexer_event=process), {"owner": "test"})

    with pytest.raises(ConnectionError):
        drain()
    assert events == ["read", "release"]
    events.clear()
    mode[0] = "send-fails"
    with pytest.raises(TimeoutError):
        drain()
    assert events == ["read", "guard", "pending", "fence", "send", "rollback", "reconcile", "close"]
    events.clear()
    mode[0] = "success"
    assert drain() == "processed"
    assert events == ["read", "guard", "pending", "fence", "send", "commit", "close", "ack"]
