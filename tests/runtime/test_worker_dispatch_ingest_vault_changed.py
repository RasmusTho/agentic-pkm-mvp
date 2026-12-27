from __future__ import annotations

from pathlib import Path

import pytest

from app.events.types import INGEST_OBJECT_DELETED, INGEST_VAULT_CHANGED, PANEL_SCAN_REQUESTED
from app.outbox.events import INDEX_EMBEDDING_REQUESTED
from app.workers import outbox_worker

pytestmark = pytest.mark.not_pg


@pytest.fixture(autouse=True)
def _select_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    # run() now idles the whole tick when no vault is selected (#2407), mirroring
    # run_once. These tests exercise the vault-present dispatch path, so pin a
    # selected vault; the no-vault idle behavior is covered separately in
    # tests/workers/test_outbox_worker*.py.
    monkeypatch.setattr(
        outbox_worker, "_resolve_optional_vault_root", lambda *_a, **_k: Path("/tmp/vault")
    )


def test_worker_run_dispatches_ingest_vault_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[dict] = []

    def fake_handle(
        payload, *, vault_root=None, trace_id=None, source_vault_binding_id=None, payload_schema=None
    ):
        called.append({"payload": dict(payload), "trace_id": trace_id})
        return outbox_worker.WorkerIngestSummary(ingested=0)

    monkeypatch.setattr(outbox_worker, "handle_ingest_vault_changed", fake_handle)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda _msg_id: True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    vault_root = tmp_path / "vault"
    note_path = vault_root / "Inbox" / "note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("---\ntitle: note\n---\n\nBody\n", encoding="utf-8")

    messages = [
        {
            "id": "1",
            "topic": INGEST_VAULT_CHANGED,
            "payload": {
                "vault_path": str(note_path),
                "relative_path": "Inbox/note.md",
                "event_id": "evt-1",
                "trace_id": "trace-1",
            },
        }
    ]

    def fake_poll():
        if messages:
            return messages.pop(0)
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", fake_poll)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "9999")

    outbox_worker.run(interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None, stop_after_ticks=2)

    assert called == [
        {
            "payload": {
                "vault_path": str(note_path),
                "relative_path": "Inbox/note.md",
                "event_id": "evt-1",
                "trace_id": "trace-1",
            },
            "trace_id": "trace-1",
        }
    ]


def test_worker_run_dispatches_ingest_object_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[dict[str, object]] = []
    acked: list[str] = []

    def fake_handle_deleted(payload, *, vault_root: Path | None = None):
        called.append({"payload": dict(payload), "vault_root": vault_root})

    monkeypatch.setattr(outbox_worker, "handle_ingest_object_deleted", fake_handle_deleted)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda msg_id: acked.append(str(msg_id)) or True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    messages = [
        {
            "id": "del-1",
            "topic": INGEST_OBJECT_DELETED,
            "payload": {
                "uuid": "u-del-1",
                "path": "/tmp/vault/Inbox/deleted.md",
                "deleted": True,
                "event_id": "evt-del-1",
                "trace_id": "trace-del-1",
            },
        }
    ]

    def fake_poll():
        if messages:
            return messages.pop(0)
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", fake_poll)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "9999")

    outbox_worker.run(interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None, stop_after_ticks=2)

    assert called == [
        {
            "payload": {
                "uuid": "u-del-1",
                "path": "/tmp/vault/Inbox/deleted.md",
                "deleted": True,
                "event_id": "evt-del-1",
                "trace_id": "trace-del-1",
            },
            "vault_root": Path("/tmp/vault"),
        }
    ]
    assert acked == ["del-1"]


def _prepare_panel_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from app.instance import background_supervisor
    from app.settings import ingestion

    vault = tmp_path / "vault"
    (vault / "Inbox").mkdir(parents=True)
    monkeypatch.setattr(outbox_worker, "_resolve_optional_vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(outbox_worker, "_resolve_worker_binding_runtime", lambda *_a: None)
    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *_a: True)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "maybe_start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)
    monkeypatch.setattr(outbox_worker, "resolve_worker_heartbeat_path", lambda: tmp_path / "heartbeat")
    monkeypatch.setattr(background_supervisor, "durable_background_root", lambda: (False, None))
    monkeypatch.setattr(ingestion, "ingest_settings", lambda **_: None)
    monkeypatch.setattr(outbox_worker, "_use_db_outbox", lambda: False)
    monkeypatch.setattr(outbox_worker, "_outbox_audit_path", lambda: tmp_path / "outbox.jsonl")
    return vault


def test_worker_run_dispatches_panel_scan_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _prepare_panel_worker(tmp_path, monkeypatch)
    note = vault / "Inbox" / "panel.md"
    note.write_text("---\nuuid: 00000000-0000-0000-0000-000000000001\ntitle: Panel\n---\nBody\n", encoding="utf-8")
    monkeypatch.setattr(outbox_worker, "resolve_canonical_object_id", lambda value: value)
    monkeypatch.setattr(outbox_worker, "_assert_profile_ingestible", lambda *a, **k: None)
    called: list[dict] = []
    operations: list[tuple[str, str]] = []
    acked: list[str] = []

    def refresh_panel(*, note_uuid, note_path, raw_text, trace_id, vault_root):
        operations.append(("refresh", trace_id))
        assert note_path == note and vault_root == vault
        assert note_uuid == "00000000-0000-0000-0000-000000000001"
        assert "Body" in raw_text

    def execute_panel(note_uuid, *, trace_id, **kwargs):
        from types import SimpleNamespace

        operations.append(("execute", trace_id))
        assert kwargs["vault_root"] == vault and kwargs["trigger"] == "watcher"
        return SimpleNamespace(emitted_count=0)

    dispatch = outbox_worker._dispatch_topic

    def observe_dispatch(topic, payload, **kwargs):
        called.append(dict(payload))
        return dispatch(topic, payload, **kwargs)

    monkeypatch.setattr(outbox_worker, "_dispatch_topic", observe_dispatch)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda msg_id: acked.append(str(msg_id)) or True)
    messages = [{"id": "panel-1", "topic": PANEL_SCAN_REQUESTED, "payload": {
        "vault_path": str(note), "relative_path": "Inbox/panel.md",
        "event_id": "evt-panel-1", "trace_id": "trace-panel-1",
    }}]
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", lambda: messages.pop(0) if messages else None)
    handlers = outbox_worker.WorkerHandlers(refresh_panel=refresh_panel, execute_panel=execute_panel)
    outbox_worker.run(interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
                      stop_after_ticks=2, handlers=handlers)
    assert called == [{"vault_path": str(note), "relative_path": "Inbox/panel.md",
                       "event_id": "evt-panel-1", "trace_id": "trace-panel-1"}]
    assert operations == [("refresh", "trace-panel-1"), ("execute", "trace-panel-1")]
    assert acked == ["panel-1"]


def test_worker_run_acks_panel_scan_requested_after_retry_budget_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _prepare_panel_worker(tmp_path, monkeypatch)
    acked: list[str] = []
    attempts: list[str] = []
    monkeypatch.setattr(outbox_worker, "_stabilized_note_text", lambda _path: None)
    monkeypatch.setattr(outbox_worker, "_queue_transient_retry", lambda *a, **k: attempts.append("retry") or False)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda msg_id: acked.append(str(msg_id)) or True)

    def unexpected_effect(*args, **kwargs):
        pytest.fail("exhausted retry must not run a panel effect")

    messages = [{"id": "panel-exhausted-1", "topic": PANEL_SCAN_REQUESTED, "payload": {
        "vault_path": str(vault / "Inbox" / "panel.md"), "relative_path": "Inbox/panel.md",
        "trace_id": "trace-panel-1", "_worker_retry_count": 3,
    }}]
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", lambda: messages.pop(0) if messages else None)
    handlers = outbox_worker.WorkerHandlers(refresh_panel=unexpected_effect, execute_panel=unexpected_effect)
    outbox_worker.run(interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
                      stop_after_ticks=2, handlers=handlers)
    assert attempts == ["retry"]
    assert acked == ["panel-exhausted-1"]


def test_production_panel_operations_are_composed() -> None:
    from app.agents.panel_agent import execution
    from app.cli.outbox_worker import production_outbox_handlers

    handlers = production_outbox_handlers()
    assert handlers.refresh_panel is execution.refresh_panel_note_object
    assert handlers.execute_panel is execution.run_panel_note_execution


def test_worker_run_dispatches_index_embedding_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[dict] = []
    acked: list[str] = []

    def fake_process(evt, *, before_effect):
        before_effect()
        called.append(dict(evt))

    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *_: True)

    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda msg_id: acked.append(str(msg_id)) or True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    messages = [
        {
            "id": "embed-1",
            "topic": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "11111111-1111-1111-1111-111111111111", "trace_id": "trace-embed-1"},
        }
    ]

    def fake_poll():
        if messages:
            return messages.pop(0)
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", fake_poll)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "9999")

    outbox_worker.run(
        interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
        stop_after_ticks=2, handlers=outbox_worker.WorkerHandlers(process_indexer_event=fake_process),
    )

    assert called == [
        {
            "event": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "11111111-1111-1111-1111-111111111111", "trace_id": "trace-embed-1"},
            "trace_id": "trace-embed-1",
        }
    ]
    assert acked == ["embed-1"]


def test_worker_run_preserves_trace_id_from_db_event_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[dict] = []

    def fake_process(evt, *, before_effect):
        before_effect()
        called.append(dict(evt))

    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *_: True)

    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda _msg_id: True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    messages = [
        {
            "id": "embed-2",
            "topic": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "22222222-2222-2222-2222-222222222222"},
            "event": {"trace_id": "trace-from-envelope"},
        }
    ]

    def fake_poll():
        if messages:
            return messages.pop(0)
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", fake_poll)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "9999")

    outbox_worker.run(
        interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
        stop_after_ticks=2, handlers=outbox_worker.WorkerHandlers(process_indexer_event=fake_process),
    )

    assert called == [
        {
            "event": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "22222222-2222-2222-2222-222222222222"},
            "trace_id": "trace-from-envelope",
        }
    ]


def test_worker_run_preserves_trace_id_from_db_event_model(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[dict] = []

    class EventEnvelope:
        trace_id = "trace-from-model"

    def fake_process(evt, *, before_effect):
        before_effect()
        called.append(dict(evt))

    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *_: True)

    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda _msg_id: True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    messages = [
        {
            "id": "embed-3",
            "topic": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "33333333-3333-3333-3333-333333333333"},
            "event": EventEnvelope(),
        }
    ]

    def fake_poll():
        if messages:
            return messages.pop(0)
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", fake_poll)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "9999")

    outbox_worker.run(
        interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
        stop_after_ticks=2, handlers=outbox_worker.WorkerHandlers(process_indexer_event=fake_process),
    )

    assert called == [
        {
            "event": INDEX_EMBEDDING_REQUESTED,
            "payload": {"object_id": "33333333-3333-3333-3333-333333333333"},
            "trace_id": "trace-from-model",
        }
    ]
