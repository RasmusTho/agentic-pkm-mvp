"""The tick log stays bounded and a self-stopped watcher is reported (#6832)."""

from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

import json
from pathlib import Path

import pytest

from app.cli.health import _suggested_actions
from app.health_contract import _watcher_observation_snapshot
from app.observability.status_service import _get_watcher_automation_status
from app.runtime.health_probe import _watcher_runtime_status
from app.watcher import events, registry
from tests.helpers.vault_settings import initialize_test_vault

LIMIT = 2_000


def _write_tick(path: Path, index: int) -> None:
    registry.write_tick_diagnostics(
        path, {"tick_start_ts": f"tick-{index:04d}", "kill_switch": True}, None, "ingest"
    )


def _timestamps(path: Path) -> list[str]:
    return [json.loads(line)["timestamp"] for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def tick_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(events, "TICK_LOG_MAX_BYTES", LIMIT)
    return tmp_path / "logs" / "watcher_tick-20260828-210535.jsonl"


def test_tick_log_rotates_at_limit(tick_log: Path) -> None:
    _write_tick(tick_log, 0)
    record_size = tick_log.stat().st_size
    previous = tick_log.with_name(tick_log.name + ".1")

    for index in range(1, 40):
        _write_tick(tick_log, index)
        assert tick_log.stat().st_size < LIMIT + record_size

    assert sorted(tick_log.parent.iterdir()) == [tick_log, previous]
    assert previous.stat().st_size < LIMIT + record_size
    kept = _timestamps(previous) + _timestamps(tick_log)
    assert kept == [f"tick-{index:04d}" for index in range(40 - len(kept), 40)]


def test_tick_log_stays_bounded_when_rotation_is_refused(
    tick_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse(*_args: object) -> None:
        raise PermissionError("sticky directory")

    monkeypatch.setattr(Path, "replace", _refuse)
    _write_tick(tick_log, 0)
    record_size = tick_log.stat().st_size

    for index in range(1, 40):
        _write_tick(tick_log, index)
        assert tick_log.stat().st_size < LIMIT + record_size

    assert _timestamps(tick_log)[-1] == "tick-0039"


def test_status_reads_last_tick_after_rotation(
    tick_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WATCHER_TICK_LOG_PATH", str(tick_log))
    previous = tick_log.with_name(tick_log.name + ".1")
    index = 0
    while not previous.exists():
        _write_tick(tick_log, index)
        index += 1

    # The tick that rotated the log is the only record in the new file.
    assert len(_timestamps(tick_log)) == 1
    assert _get_watcher_automation_status().last_tick_timestamp == f"tick-{index - 1:04d}"

    # A reader that arrives between the rename and the next append.
    tick_log.unlink()
    assert _get_watcher_automation_status().last_tick_timestamp == f"tick-{index - 2:04d}"


def test_tripped_kill_switch_is_degraded_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    initialize_test_vault(vault)
    note = vault / "notes" / "note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Note\n", encoding="utf-8")
    stop_file = tmp_path / "WATCHER_STOP"
    for name, value in {
        "PKM_SETTINGS_PROFILE": "lab",
        "WATCHER_ENABLE": "1",
        "WATCHER_VAULT_PATH": str(vault),
        "WATCHER_DEBOUNCE_MS": "0",
        "WATCHER_SUMMARY_INTERVAL": "0",
        "WATCHER_MAX_BAD_TICKS": "1",
        "WATCHER_STOP_FILE": str(stop_file),
        "WATCHER_TICK_LOG_PATH": str(tmp_path / "watcher_tick.jsonl"),
        "WATCHER_HEARTBEAT_PATH": str(tmp_path / "watcher_heartbeat.json"),
        "WATCHER_STATE_DIR": str(tmp_path / "state"),
        "INDEX_OUTBOX_PATH": str(tmp_path / "outbox.jsonl"),
    }.items():
        monkeypatch.setenv(name, value)
    config_path = tmp_path / "watchers.yaml"
    config_path.write_text(
        "watchers:\n"
        "  - name: ingest\n"
        '    scope_glob: "**/*.md"\n'
        "    debounce_ms: 0\n"
        "    rate_limit_per_min: 100000\n"
        "    backoff_seconds: 0\n"
        "    emit_event: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(registry.time, "sleep", lambda _seconds: None)

    registry.run_registry_forever(config_path, max_ticks=2, ingest_changed_payload=observed_ingest_payload())
    healthy = _watcher_runtime_status()
    assert healthy["ok"] is True
    assert "stop_reason" not in healthy
    assert "reason" not in _watcher_observation_snapshot()

    def _fail(**_kwargs: object) -> str:
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(registry, "_emit_watch_event", _fail)
    note.write_text("# Note\n\nedited body\n", encoding="utf-8")
    registry.run_registry_forever(config_path, max_ticks=3, ingest_changed_payload=observed_ingest_payload())

    reason = stop_file.read_text(encoding="utf-8").strip()
    assert reason.startswith("WATCHER_STOP_TRIPPED: scanned=")

    runtime = _watcher_runtime_status()
    assert (runtime["ok"], runtime["status"], runtime["paused"]) == (False, "degraded", True)
    assert runtime["stop_reason"] == reason
    assert reason in runtime["detail"]

    observation = _watcher_observation_snapshot()
    assert (observation["state"], observation["healthy"]) == ("degraded", False)
    assert observation["reason"] == reason

    actions = {item["id"]: item for item in _suggested_actions({}, {"watcher": runtime})}
    assert reason in actions["watcher_paused"]["message"]

    # A stop file placed by hand carries no reason; the pause is still reported.
    stop_file.write_text("", encoding="utf-8")
    registry.run_registry_forever(config_path, max_ticks=1, ingest_changed_payload=observed_ingest_payload())
    manual = _watcher_runtime_status()
    assert (manual["status"], manual["paused"]) == ("degraded", True)
    assert "stop_reason" not in manual
    assert _watcher_observation_snapshot()["reason"] == "watcher paused by its stop file"
