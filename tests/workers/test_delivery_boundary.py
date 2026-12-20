"""#6872: real worker dispatch and database-backed claim recovery proof."""

from __future__ import annotations

import os
import time
from pathlib import Path

import psycopg
import pytest

from app.outbox import claims
from app.outbox import diagnostics
from app.workers import many_binding_dispatch as dispatch
from app.workers import outbox_worker
from tests._mvr06b_handoff_harness import stub_settings_reload
from tests._mvr06d_many_binding_harness import (
    emit_stage,
    many_binding_instance,
    rows,
    supervisor_for,
    upgrade,
)


pytestmark = pytest.mark.pg


class _Crash(BaseException):
    pass


@pytest.fixture
def pg_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        pytest.fail("#6872 delivery proof requires DATABASE_URL from the isolated PostgreSQL harness")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("create extension if not exists vector")
    upgrade(dsn, "head")
    stub_settings_reload(monkeypatch)
    monkeypatch.delenv("VAULT_ROOT", raising=False)
    monkeypatch.delenv("VAULT_ROOT_PROD", raising=False)
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.setenv("WORKER_CLAIM_LEASE_SECONDS", "1")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "index-outbox.jsonl"))
    runtime, a, b, _rest = many_binding_instance(tmp_path, monkeypatch, dsn=dsn)
    return runtime, a.vault_binding_id, b.vault_binding_id, dsn


def _row(dsn: str, row_id: str) -> dict[str, object]:
    found = rows(
        dsn,
        "select delivered_at is not null, claim_phase, effect_outcome, claim_token "
        "from outbox where id = %s",
        (row_id,),
    )
    assert found, row_id
    delivered, phase, outcome, token = found[0]
    return {"delivered": delivered, "phase": phase, "outcome": outcome, "token": token}


def _crash_at(row_id: str) -> None:
    def fault(stage: str, claim: object = None) -> None:
        if stage == "effect_committed" and getattr(claim, "row_id", None) == row_id:
            raise _Crash(stage)

    dispatch._claim_fault_point = fault


def _drive(dispatcher: dispatch.ManyBindingDispatcher, dsn: str, row_id: str) -> None:
    for _ in range(8):
        dispatcher.tick()
        if _row(dsn, row_id)["delivered"]:
            return
    assert _row(dsn, row_id)["delivered"], row_id


def test_worker_delivery_contract(
    pg_delivery, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicates, wrong scopes, crashes and diagnostic failures retain DB authority."""

    runtime, binding_a, binding_b, dsn = pg_delivery

    # Duplicate producer delivery is absorbed by the deterministic DB key.
    duplicate = emit_stage(runtime, binding_a, "duplicate-boundary")
    from app.instance.scalar_binding_runtime import background_effect_runtime, frozen_binding_effect
    from app.knowledge_acquisition.stage_events import emit_stage_completed

    producer = supervisor_for(runtime, "producer")
    producer.start_all()
    with producer.effect(binding_a) as lifecycle:
        with frozen_binding_effect(background_effect_runtime(producer, lifecycle)):
            assert emit_stage_completed(
                stage="candidate", stage_version=1, content_identity="duplicate-boundary"
            ) == ""
    assert rows(
        dsn,
        "select count(*) from outbox where topic = %s and payload #>> '{payload,content_identity}' = %s",
        ("knowledge_acquisition.stage.completed", "duplicate-boundary"),
    ) == [(1,)]
    _drive(dispatch.ManyBindingDispatcher(supervisor_for(runtime, "worker"), owner="duplicate"), dsn, duplicate)
    assert len(
        rows(
            dsn,
            "select id from outbox where topic = %s and payload #>> '{payload,content_identity}' = %s",
            ("knowledge_acquisition.candidate.ready_for_triage", "duplicate-boundary"),
        )
    ) == 1

    # A claim under the wrong binding cannot see the row; the real worker can.
    wrong_binding = emit_stage(runtime, binding_a, "wrong-binding-boundary")
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert claims.claim_next(
            conn,
            owner="wrong-binding",
            vault_binding_id=binding_b,
            lease_seconds=30,
            topics=("knowledge_acquisition.stage.completed",),
        ) is None
    _drive(dispatch.ManyBindingDispatcher(supervisor_for(runtime, "worker"), owner="right-binding"), dsn, wrong_binding)

    # A process crash after the durable effect leaves a recoverable claim, not a replay.
    crashed = emit_stage(runtime, binding_a, "crash-boundary")
    _crash_at(crashed)
    worker = dispatch.ManyBindingDispatcher(supervisor_for(runtime, "worker"), owner="crasher")
    with pytest.raises(_Crash):
        for _ in range(8):
            worker.tick()
    stranded = _row(dsn, crashed)
    assert stranded["outcome"] == "applied" and not stranded["delivered"]
    assert len(
        rows(
            dsn,
            "select id from outbox where topic = %s and payload #>> '{payload,content_identity}' = %s",
            ("knowledge_acquisition.candidate.ready_for_triage", "crash-boundary"),
        )
    ) == 1

    # A successful diagnostic append is evidence only; it cannot acknowledge or replay
    # the stranded DB row. Recovery later acknowledges the already-committed effect.
    audit_path = tmp_path / "diagnostic.jsonl"
    assert diagnostics.append_diagnostic_record(
        audit_path,
        {"event": "worker.audit", "event_id": "audit-success", "payload": {"row": crashed}},
        require_event_id=True,
    )
    assert not _row(dsn, crashed)["delivered"]
    dispatch._claim_fault_point = lambda stage, claim=None: None
    time.sleep(1.2)
    _drive(dispatch.ManyBindingDispatcher(supervisor_for(runtime, "worker"), owner="recovery"), dsn, crashed)
    recovered = _row(dsn, crashed)
    assert recovered["delivered"] and recovered["outcome"] == "applied"
    assert len(
        rows(
            dsn,
            "select id from outbox where topic = %s and payload #>> '{payload,content_identity}' = %s",
            ("knowledge_acquisition.candidate.ready_for_triage", "crash-boundary"),
        )
    ) == 1

    # A diagnostic sink failure is non-authoritative and must not fabricate a DB signal.
    def fail_audit(*args, **kwargs):
        raise OSError("diagnostic sink unavailable")

    monkeypatch.setattr(outbox_worker, "append_jsonl_outbox_event", fail_audit)
    outbox_worker._emit_ka_consumer_signal(
        "knowledge_acquisition.candidate.ready_for_triage",
        content_identity="audit-failure-boundary",
        fingerprint="candidate:1",
        payload={"content_identity": "audit-failure-boundary"},
        trace_id=None,
        source_vault_binding_id=binding_a,
    )
    assert rows(
        dsn,
        "select id from outbox where topic = %s and payload #>> '{payload,content_identity}' = %s",
        ("knowledge_acquisition.candidate.ready_for_triage", "audit-failure-boundary"),
    ) == []
