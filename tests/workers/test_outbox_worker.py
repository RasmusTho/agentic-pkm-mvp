"""Production-loop no-vault idle + dispatch-table parity coverage for #2407.

PR #2399 (#2384 slice 05B) added the no-vault idle guard to
``outbox_worker.run_once(vault_root=None)``, but the production daemon
``run()`` still polled and dispatched directly. On a no-vault boot with queued
vault-bound work (e.g. ``ingest.vault.changed``) the handler raised
``NoVaultSelectedError``, which is non-transient, so the row was poison-counted
until dead-lettered instead of staying queued until a vault is selected.

These tests lock in two guarantees for #2407:

1. The production ``run()`` loop idles before polling/dispatching when no vault
   is selected; queued vault-bound rows are not dead-lettered solely due to the
   no-vault state.
2. ``run_once`` dispatches every supported topic through the real dispatch table
   rather than acking a supported-but-unhandled topic as if it were unsupported.
"""

from __future__ import annotations

import json
import os
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest

from app.cli.outbox_worker import production_outbox_handlers
from app.components.dispatch_failure import DispatchFailure, classify_dispatch_failure
from app.events.types import INGEST_VAULT_CHANGED, PROMOTE_INTENT_CREATED
import app.workers.outbox_worker as outbox_worker

pytestmark = pytest.mark.not_pg


def test_legacy_worker_launch_execs_canonical_entrypoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pinned Compose roots still launch the old module during image upgrades."""
    def capture_exec(path: str, argv: list[str]) -> None:
        assert path == sys.executable
        assert argv == [sys.executable, "-m", "app.cli.outbox_worker"]
        raise SystemExit(0)

    monkeypatch.setattr(os, "execv", capture_exec)
    monkeypatch.setattr(sys, "argv", [outbox_worker.__file__])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(outbox_worker.__file__, run_name="__main__")
    assert stopped.value.code == 0


def test_run_idles_without_vault_before_dispatching_vault_bound_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The production daemon idles on no-vault instead of dead-lettering rows.

    With no vault selected the loop must not poll/dispatch a vault-bound row;
    it must not call ``poll_outbox_one``, ``handle_ingest_vault_changed``, or
    dead-letter anything. Queued rows stay queued until a vault is selected.
    """
    monkeypatch.delenv("VAULT_ROOT", raising=False)
    monkeypatch.delenv("VAULT_ROOT_DEV", raising=False)
    monkeypatch.delenv("VAULT_ROOT_TEST", raising=False)
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.chdir(tmp_path)

    # No /app/vault legacy mount and no selected vault: the loop must idle.
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    def _fail_poll() -> None:  # pragma: no cover - asserts it is never called
        raise AssertionError("poll_outbox_one must not run when no vault is selected")

    dead_letters: list[Any] = []

    def _fail_dispatch(*_a: Any, **_k: Any) -> None:  # pragma: no cover
        raise AssertionError("vault-bound handler must not run when no vault is selected")

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", _fail_poll)
    monkeypatch.setattr(outbox_worker, "handle_ingest_vault_changed", _fail_dispatch)
    monkeypatch.setattr(
        outbox_worker,
        "_dead_letter_outbox_message",
        lambda *a, **k: dead_letters.append((a, k)),
    )

    # The loop should complete its ticks by idling, never raising on the missing vault.
    outbox_worker.run(
        interval=0.0,
        heartbeat_interval=9999,
        log_heartbeat_interval=None,
        stop_after_ticks=3,
    )

    assert dead_letters == []
    assert not (tmp_path / "vault").exists()


def test_run_once_uses_real_dispatch_table_for_supported_topics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``run_once`` dispatches supported topics via the real dispatch table.

    A supported topic that ``run()`` handles (here ``promote.intent.created``)
    must not be silently acked as unsupported when delegated through
    ``run_once``; it must reach its real handler and then ack.
    """
    vault = tmp_path / "selected-vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)

    message = {
        "id": "row-1",
        "topic": PROMOTE_INTENT_CREATED,
        "payload": {"trace_id": "trace-promote", "event_id": "evt-1"},
    }
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", lambda: message)

    consumed: list[dict[str, Any]] = []

    def _fake_consume(payload: Any, **kwargs: Any) -> None:
        consumed.append({"payload": dict(payload), "kwargs": kwargs})

    # The process composition binds the promotion consumer.
    import app.promotion.consumer as promotion_consumer

    monkeypatch.setattr(
        promotion_consumer, "consume_promotion_intent_payload", _fake_consume
    )

    acked: list[str] = []
    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *a: True)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(mid) or True)

    result = outbox_worker.run_once(vault_root=None, handlers=production_outbox_handlers())

    # The real handler ran for the supported topic (not acked as "unsupported").
    assert len(consumed) == 1
    assert consumed[0]["payload"]["trace_id"] == "trace-promote"
    assert acked == ["row-1"]
    assert result.state == "processed"
    assert result.processed == 1


def test_panel_scan_skips_read_only_derived_without_uuid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Byte-owned derived notes are terminal no-ops before UUID healing."""
    vault_root = tmp_path / "vault"
    note_path = vault_root / "Daily Briefings" / "brief.md"
    note_path.parent.mkdir(parents=True)
    original = (
        "---\n"
        "agent_maintained: true\n"
        "read_only: true\n"
        "authority_role: derived\n"
        "---\n"
        "# Daily briefing\n"
    ).encode("utf-8")
    note_path.write_bytes(original)

    monkeypatch.setattr(
        outbox_worker,
        "_maybe_heal_uuid",
        lambda *_args, **_kwargs: pytest.fail("derived artifact must not heal UUID"),
    )
    monkeypatch.setattr(
        outbox_worker,
        "_queue_transient_retry",
        lambda *_args, **_kwargs: pytest.fail("derived artifact must not enqueue retry"),
    )
    monkeypatch.setattr(
        "app.agents.panel_agent.execution.refresh_panel_note_object",
        lambda *_args, **_kwargs: pytest.fail("derived artifact must not refresh panel state"),
    )
    monkeypatch.setattr(
        "app.agents.panel_agent.execution.run_panel_note_execution",
        lambda *_args, **_kwargs: pytest.fail("derived artifact must not execute panel actions"),
    )

    summary = outbox_worker.handle_panel_scan_requested(
        {
            "vault_path": str(note_path),
            "relative_path": "Daily Briefings/brief.md",
            "hash": "brief-hash",
            "mtime": 123.0,
        },
        vault_root=vault_root,
        handlers=production_outbox_handlers(),
    )

    assert summary.emitted == 0
    assert summary.deferred is False
    assert note_path.read_bytes() == original


def test_panel_scan_read_only_policy_is_exact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the complete derived policy skips; UUID and ordinary notes still scan."""
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    skipped_with_uuid = vault_root / "derived-with-uuid.md"
    partial = vault_root / "partial-policy.md"
    editable = vault_root / "editable.md"
    skipped_with_uuid.write_text(
        "---\n"
        "uuid: 00000000-0000-0000-0000-000000000001\n"
        "agent_maintained: true\n"
        "read_only: true\n"
        "authority_role: derived\n"
        "---\n"
        "derived bytes\n",
        encoding="utf-8",
    )
    partial.write_text(
        "---\n"
        "uuid: 00000000-0000-0000-0000-000000000002\n"
        "agent_maintained: true\n"
        "read_only: true\n"
        "authority_role: source\n"
        "---\n"
        "partial policy\n",
        encoding="utf-8",
    )
    editable.write_text(
        "---\n"
        "uuid: 00000000-0000-0000-0000-000000000003\n"
        "---\n"
        "editable note\n",
        encoding="utf-8",
    )

    refreshed: list[str] = []
    executed: list[str] = []

    class _Execution:
        emitted_count = 0

    monkeypatch.setattr(outbox_worker, "resolve_canonical_object_id", lambda value: value)
    monkeypatch.setattr(
        "app.agents.panel_agent.execution.refresh_panel_note_object",
        lambda *, note_uuid, **_kwargs: refreshed.append(note_uuid),
    )
    monkeypatch.setattr(
        "app.agents.panel_agent.execution.run_panel_note_execution",
        lambda note_uuid, **_kwargs: executed.append(note_uuid) or _Execution(),
    )

    derived_summary = outbox_worker.handle_panel_scan_requested(
        {"vault_path": str(skipped_with_uuid), "relative_path": skipped_with_uuid.name},
        vault_root=vault_root,
        handlers=production_outbox_handlers(),
    )
    partial_summary = outbox_worker.handle_panel_scan_requested(
        {"vault_path": str(partial), "relative_path": partial.name},
        vault_root=vault_root,
        handlers=production_outbox_handlers(),
    )
    editable_summary = outbox_worker.handle_panel_scan_requested(
        {"vault_path": str(editable), "relative_path": editable.name},
        vault_root=vault_root,
        handlers=production_outbox_handlers(),
    )

    assert derived_summary.emitted == 0
    assert partial_summary.emitted == 0
    assert editable_summary.emitted == 0
    assert refreshed == [
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000003",
    ]
    assert executed == refreshed


def test_run_once_still_processes_vault_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression guard: existing supported topics keep their real handler."""
    vault = tmp_path / "selected-vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)

    message = {
        "id": "row-2",
        "topic": INGEST_VAULT_CHANGED,
        "payload": {"trace_id": "trace-ingest"},
    }
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", lambda: message)

    handled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        outbox_worker,
        "handle_ingest_vault_changed",
        lambda payload, **kwargs: handled.append({"payload": dict(payload), "kwargs": kwargs}),
    )
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda _mid: None)

    result = outbox_worker.run_once(vault_root=None)

    assert len(handled) == 1
    assert result.state == "processed"


def test_store_schema_missing_is_transient_never_dead_letters() -> None:
    """Schema-missing is boot-ordering, not poison (KERNEL-04, #2766).

    On a fresh stack the worker/watcher containers depend only on the db
    service while `alembic upgrade head` runs in the api/agent-service boot
    path, so the first dispatches can hit an unmigrated database. The
    shared dispatch classification must treat
    `StoreSchemaMissingError` — raised by the assert-only store preflight —
    as transient so the row stays pending for crash-retry under supervision
    instead of burning the poison budget and dead-lettering ingest events.
    """
    from app.db.errors import StoreSchemaMissingError

    exc = StoreSchemaMissingError(
        "Missing store table(s) ['store_objects'] in the configured Postgres. "
        "Store schema is migration-owned (KERNEL-04, #2766): run 'alembic upgrade head'."
    )
    assert classify_dispatch_failure(exc) is DispatchFailure.TRANSIENT

    # Also transient when wrapped mid-chain, as handlers re-raise with context.
    try:
        try:
            raise exc
        except StoreSchemaMissingError as inner:
            raise RuntimeError("handler wrapper") from inner
    except RuntimeError as wrapped:
        assert classify_dispatch_failure(wrapped) is DispatchFailure.TRANSIENT

    # Guard the boundary: a plain RuntimeError (poison payload class) must NOT
    # ride the schema-missing exemption.
    assert classify_dispatch_failure(RuntimeError("boom")) is DispatchFailure.PERMANENT


def test_schema_violation_dead_letters_at_dispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """KERNEL-08 (#2770): an invalid registered-schema payload dead-letters immediately.

    Drives the production dispatch entrypoint (`_dispatch_topic` via the
    `run()` consume loop): a row tagged with a registered schema version whose
    payload violates that schema must dead-letter with reason
    `schema_violation` and must never reach the real topic handler (no partial
    processing), on the very first attempt (no poison-retry budget spent).
    """
    from app.events.models import new_event

    vault = tmp_path / "selected-vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)

    # index.embedding.requested.v1 requires payload.object_id; this payload lacks it.
    bad_payload = {"not_object_id": "x"}
    tagged_event = new_event(
        event_type="index.embedding.requested",
        payload=bad_payload,
        meta={"payload_schema": "index.embedding.requested.v1"},
    )
    message = {
        "id": "row-schema-violation",
        "topic": "index.embedding.requested",
        "payload": bad_payload,
        "event": tagged_event,
    }

    poll_calls = {"count": 0}

    def _poll_once():
        poll_calls["count"] += 1
        if poll_calls["count"] == 1:
            return message
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", _poll_once)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    def _fail_handler(*_a: Any, **_k: Any) -> None:  # pragma: no cover - must never run
        raise AssertionError("real topic handler must not run on a schema violation")


    dead_letters: list[dict[str, Any]] = []

    def _capture_dead_letter(
        topic,
        payload,
        *,
        message_id,
        reason,
        attempts,
        trace_id,
        error,
        source_vault_binding_id,
        **_kwargs,
    ):
        dead_letters.append(
            {
                "topic": topic,
                "payload": dict(payload),
                "message_id": message_id,
                "reason": reason,
                "attempts": attempts,
            }
        )

    monkeypatch.setattr(outbox_worker, "_dead_letter_outbox_message", _capture_dead_letter)

    acked: list[str] = []
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(mid) or True)

    outbox_worker.run(
        interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
        stop_after_ticks=2, handlers=outbox_worker.WorkerHandlers(process_indexer_event=_fail_handler),
    )

    assert len(dead_letters) == 1
    assert dead_letters[0]["topic"] == "index.embedding.requested"
    assert dead_letters[0]["reason"] == "schema_violation"
    assert dead_letters[0]["message_id"] == "row-schema-violation"
    assert acked == ["row-schema-violation"]


def test_run_dead_letters_malformed_panel_note_uuid_without_worker_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A malformed stored panel UUID is poison for one row, not the worker.

    Exercise the production ``run()`` consume path rather than the UUID helper
    in isolation: the worker must keep running long enough to write a heartbeat
    after it has recorded and acknowledged the malformed event.
    """
    vault = tmp_path / "selected-vault"
    note = vault / "Inbox" / "malformed-panel.md"
    note.parent.mkdir(parents=True)
    source = "---\ntitle: Broken panel\nuuid: not-a-uuid\n---\n\n- [ ] Keep this source unchanged\n"
    note.write_text(source, encoding="utf-8")
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(audit_path))
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)

    message = {
        "id": "row-panel-bad-uuid",
        "topic": outbox_worker.PANEL_SCAN_REQUESTED,
        "payload": {
            "vault_path": str(note),
            "relative_path": "Inbox/malformed-panel.md",
            "trace_id": "trace-panel-bad-uuid",
        },
    }
    polled = False

    def poll_once():
        nonlocal polled
        if polled:
            return None
        polled = True
        return message

    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *a: True)
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", poll_once)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL", "0")

    acked: list[str] = []
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(str(mid)))
    heartbeats: list[dict[str, object]] = []
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **kwargs: heartbeats.append(kwargs))

    outbox_worker.run(
        interval=0.0, heartbeat_interval=0, log_heartbeat_interval=None, stop_after_ticks=2,
        handlers=production_outbox_handlers(),
    )

    assert acked == ["row-panel-bad-uuid"]
    receipt = json.loads(audit_path.read_text(encoding="utf-8"))
    assert receipt["event"] == outbox_worker.OUTBOX_EVENT_DEAD_LETTERED
    assert receipt["payload"] == {
        "original_topic": outbox_worker.PANEL_SCAN_REQUESTED,
        "original_event_id": "",
        "outbox_id": "row-panel-bad-uuid",
        "reason": "invalid_note_uuid",
        "attempts": 0,
        "error": "invalid panel note uuid: not-a-uuid",
    }
    assert heartbeats and heartbeats[-1]["processed_total"] == 1
    assert note.read_text(encoding="utf-8") == source



def test_blocked_singleton_is_not_progress_and_does_not_starve_other_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *a: False)
    rows = iter([
        {"id": "blocked", "topic": PROMOTE_INTENT_CREATED, "payload": {}},
        {"id": "other", "topic": INGEST_VAULT_CHANGED, "payload": {}},
    ])
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", lambda *a, **k: next(rows))
    dispatched: list[str] = []
    acked: list[str] = []
    beats: list[dict[str, Any]] = []

    def dispatch(topic, payload, **kwargs):
        dispatched.append(kwargs["message"]["id"])

    def heartbeat(**kwargs):
        beats.append({**kwargs, "processed_by_event": dict(kwargs["processed_by_event"])})

    monkeypatch.setattr(outbox_worker, "_dispatch_topic", dispatch)
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(mid) or True)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", heartbeat)
    outbox_worker.run(
        interval=0, heartbeat_interval=0, stop_after_ticks=2,
        handlers=production_outbox_handlers(),
    )
    assert dispatched == acked == ["other"]
    assert beats[0]["status"] == "singleton_reconciliation_required"
    assert beats[0]["processed_total"] == 0
    assert beats[0]["processed_by_event"] == {}
    assert beats[1]["processed_total"] == 1
    assert beats[1]["processed_by_event"] == {INGEST_VAULT_CHANGED: 1}

def test_schema_violation_on_grandfathered_row_is_log_only_never_dead_lettered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A pre-registry row (no payload_schema/schema_version tag) is grandfathered v0.

    Cross-task invariant #1 (docs/RUNTIME_CORRECTNESS_KERNEL/README.md): rows
    written before the registry existed must be validated log-only at
    dispatch, never dead-lettered retroactively, even if their payload would
    violate the current schema.
    """
    from app.events.models import new_event

    vault = tmp_path / "selected-vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)

    bad_payload = {"not_object_id": "x"}
    # No meta at all: this is what a genuinely pre-registry DB row looks like.
    untagged_event = new_event(event_type="index.embedding.requested", payload=bad_payload)
    message = {
        "id": "row-grandfathered",
        "topic": "index.embedding.requested",
        "payload": bad_payload,
        "event": untagged_event,
    }

    poll_calls = {"count": 0}

    def _poll_once():
        poll_calls["count"] += 1
        if poll_calls["count"] == 1:
            return message
        return None

    monkeypatch.setattr(outbox_worker, "poll_outbox_one", _poll_once)
    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)

    handled: list[Any] = []
    monkeypatch.setattr(outbox_worker, "begin_singleton_effect_attempt", lambda *_: True)

    dead_letters: list[Any] = []
    monkeypatch.setattr(
        outbox_worker,
        "_dead_letter_outbox_message",
        lambda *a, **k: dead_letters.append((a, k)),
    )

    acked: list[str] = []
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(mid) or True)

    outbox_worker.run(
        interval=0.0, heartbeat_interval=9999, log_heartbeat_interval=None,
        stop_after_ticks=2, handlers=outbox_worker.WorkerHandlers(process_indexer_event=lambda evt, *, before_effect: (before_effect(), handled.append(evt))),
    )

    assert dead_letters == []
    assert len(handled) == 1
    assert acked == ["row-grandfathered"]


def test_panel_scan_from_watcher_honours_watcher_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A watcher scan dispatched by the worker is an automatic run (#6675)."""
    from uuid import uuid4

    from app import objects as object_store_module
    from app.agents.panel_agent.agent import reset_panel_intent_dedup_store
    from app.stores import reset_store_backends

    monkeypatch.setenv("STORE_BACKEND", "memory")
    reset_store_backends()
    object_store_module._MEMORY_STORE.clear()
    reset_panel_intent_dedup_store()
    vault_root = tmp_path / "vault"
    note_uuid = str(uuid4())
    note_path = vault_root / "Notes" / "gated.md"
    note_path.parent.mkdir(parents=True)
    original = (
        f"---\nuuid: {note_uuid}\n---\n"
        "%% AI:Start %%\n## AI-instruktion\nPlease process this panel.\n"
        "## AI-åtgärder\n- [x] Archive this note\n%% AI:End %%\n"
    )
    note_path.write_text(original, encoding="utf-8")
    catalog = tmp_path / "panel-actions.md"
    catalog.write_text(
        '---\nmappings:\n  - id: "note.archive"\n    label: "Archive this note"\n'
        '    intent_type: "archival"\n    downstream_event: "note.archive"\n'
        "    manual_only: true\n    watcher_allowed: false\n---\n",
        encoding="utf-8",
    )
    outbox_path = tmp_path / "index-outbox.jsonl"
    monkeypatch.setenv("PANEL_ACTIONS_PATH", str(catalog))
    # Deterministic checkbox decisions; the gate under test is independent of the decider.
    monkeypatch.setenv("PANEL_AGENT_DECIDER", "rule")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(outbox_path))
    monkeypatch.setenv("VAULT_ROOT", str(vault_root))
    monkeypatch.setattr(outbox_worker, "_outbox_audit_path", lambda: outbox_path)
    monkeypatch.setattr(outbox_worker, "_use_db_outbox", lambda: False)

    import app.agents.panel_agent.runtime as panel_runtime

    results: list[Any] = []
    real_execute = panel_runtime.execute_panel_intent

    def _recording_execute(*args: Any, **kwargs: Any) -> Any:
        result = real_execute(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr("app.agents.panel_agent.execution.execute_panel_intent", _recording_execute)

    outbox_worker.handle_panel_scan_requested(
        {"vault_path": str(note_path), "relative_path": "Notes/gated.md", "hash": "h", "mtime": 1.0},
        vault_root=vault_root,
        handlers=production_outbox_handlers(),
    )

    assert results, "the worker did not reach the panel runtime"
    assert results[0].intent.source.trigger == "watcher"
    assert [action.details.get("reason") for action in results[0].actions] == ["watcher_not_allowed"]
    events = [json.loads(line)["event"] for line in outbox_path.read_text(encoding="utf-8").splitlines()]
    assert "note.archive" not in events
    assert note_path.exists()
