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

    # Bind the actual production composition to recording feature operations. The
    # alternate provider is passed to the same worker without changing its code.
    from app.episode_debrief import synthesis
    calls: list[object] = []

    def refresh(**kwargs):
        calls.append(("refresh", kwargs["note_uuid"], kwargs["vault_root"]))

    def execute(note_uuid, **kwargs):
        calls.append(("execute", note_uuid, kwargs["trace_id"], kwargs["trigger"],
                      kwargs["producing_binding_id"]))
        return SimpleNamespace(emitted_count=2)

    def promote(payload, **kwargs):
        calls.append(("promote", dict(payload), kwargs))

    def synthesize(payload, **kwargs):
        calls.append(("debrief", dict(payload), kwargs))
        return {"status": "ok"}

    monkeypatch.setattr(execution, "refresh_panel_note_object", refresh)
    monkeypatch.setattr(execution, "run_panel_note_execution", execute)
    monkeypatch.setattr(consumer, "consume_promotion_intent_payload", promote)
    monkeypatch.setattr(synthesis, "synthesize_debrief", synthesize)
    production = production_outbox_handlers()
    substitute = worker.WorkerHandlers(refresh, execute, promote,
        lambda payload, **kwargs: synthesize(payload, **kwargs))
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "note.md"
    note.write_text("---\nuuid: 00000000-0000-0000-0000-000000000001\n---\n# Note\n")
    monkeypatch.setattr(worker, "_resolve_worker_binding_runtime", lambda _root: None)
    monkeypatch.setattr(worker, "_assert_profile_ingestible", lambda *a, **k: None)
    monkeypatch.setattr(worker, "resolve_canonical_object_id", lambda value: value)
    monkeypatch.setattr(worker, "_use_db_outbox", lambda: False)

    @contextmanager
    def window(message, *, runtime):
        calls.append(("enter", message["topic"]))
        yield
        calls.append(("exit", message["topic"]))

    monkeypatch.setattr(worker, "worker_effect_window", window)
    monkeypatch.setattr(worker, "ack_outbox", lambda row: calls.append(("ack", row)))
    topics = (
        (PANEL_SCAN_REQUESTED, {"vault_path": str(note), "relative_path": note.name}),
        (PROMOTE_INTENT_CREATED, {"trace_id": "trace"}),
        ("debrief.trigger.created", {"trace_id": "trace"}),
    )
    results = []
    for handlers in (production, substitute):
        calls.clear()
        for topic, payload in topics:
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
    monkeypatch.setattr(claims, "release_claim", lambda *a, **k: events.append("release"))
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

    # A missing operation fails before effect admission. A bounded retry is
    # allowed, and the final failed attempt is quarantined.
    events.clear()
    with pytest.raises(worker.MissingWorkerHandler):
        worker._drain_one_under_claims(None, "binding", ("binding",), vault_root=root, handlers=None)
    assert events == ["release"]
    events.clear()
    claim.attempts = worker._resolve_max_dispatch_attempts() - 1
    with pytest.raises(worker.MissingWorkerHandler):
        worker._drain_one_under_claims(None, "binding", ("binding",), vault_root=root, handlers=None)
    assert events == ["quarantine"]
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


@contextmanager
def _window():
    yield
