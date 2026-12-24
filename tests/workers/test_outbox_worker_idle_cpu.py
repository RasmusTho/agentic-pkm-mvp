"""Idle backoff for the production outbox worker loop (#6811).

An idle worker used to re-resolve its vault binding and poll the outbox every
0.2 s, which kept about 0.6 of a core busy with no work pending. The production
``run()`` loop now doubles its sleep on each tick that handles no row, up to
``WORKER_IDLE_MAX_SLEEP_SECONDS``, and the first tick that handles a row
returns to the base ``interval``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.events.types import INGEST_VAULT_CHANGED
import app.workers.outbox_worker as outbox_worker

pytestmark = pytest.mark.not_pg


def test_idle_worker_backs_off_without_pending_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vault = tmp_path / "selected-vault"
    vault.mkdir()
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.delenv("WATCHER_VAULT_PATH", raising=False)
    monkeypatch.setenv("WORKER_IDLE_MAX_SLEEP_SECONDS", "2.0")

    message = {
        "id": "row-1",
        "topic": INGEST_VAULT_CHANGED,
        "payload": {"event_id": "6811-idle-backoff-row-1"},
    }
    # Five idle polls, one pending row, then idle again.
    polls: list[dict[str, Any] | None] = [None] * 5 + [message] + [None] * 10
    poll_calls = {"count": 0}

    def _poll(*_a: Any, **_k: Any) -> dict[str, Any] | None:
        index = poll_calls["count"]
        poll_calls["count"] += 1
        return polls[index]

    dispatched: list[str] = []
    acked: list[str] = []
    sleeps: list[float] = []

    monkeypatch.setattr(outbox_worker, "bootstrap", lambda: None)
    monkeypatch.setattr(outbox_worker, "write_worker_heartbeat", lambda **_: None)
    monkeypatch.setattr(outbox_worker, "poll_outbox_one", _poll)
    monkeypatch.setattr(
        outbox_worker, "_dispatch_topic", lambda topic, *_a, **_k: dispatched.append(topic)
    )
    monkeypatch.setattr(outbox_worker, "ack_outbox", lambda mid: acked.append(mid))
    monkeypatch.setattr(outbox_worker.time, "sleep", lambda seconds: sleeps.append(seconds))

    outbox_worker.run(
        interval=0.25,
        heartbeat_interval=9999,
        log_heartbeat_interval=None,
        stop_after_ticks=9,
    )

    # The pending row is still delivered exactly once.
    assert dispatched == [INGEST_VAULT_CHANGED]
    assert acked == ["row-1"]
    # Idle ticks never spin: every sleep is at least the base interval, grows
    # while idle, is capped, and resets to the base after the handled row.
    assert sleeps == [0.5, 1.0, 2.0, 2.0, 2.0, 0.25, 0.5, 1.0]
    assert min(sleeps) >= 0.25


def test_idle_backoff_cap_never_drops_below_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_IDLE_MAX_SLEEP_SECONDS", "0.1")
    assert outbox_worker._resolve_idle_max_sleep_seconds(0.5) == 0.5
    monkeypatch.setenv("WORKER_IDLE_MAX_SLEEP_SECONDS", "not-a-number")
    assert outbox_worker._resolve_idle_max_sleep_seconds(0.2) == 2.0
    monkeypatch.setenv("WORKER_IDLE_MAX_SLEEP_SECONDS", "0")
    assert outbox_worker._resolve_idle_max_sleep_seconds(0.2) == 2.0
    # An explicit zero interval (tests, one-shot drivers) keeps not sleeping.
    assert outbox_worker._idle_backoff_sleep(0.0, 5, 2.0) == 0.0
