"""Idle backoff for the production registry watcher loop (#6811).

``watcher run`` rescans the vault incrementally on every tick and used to sleep
only ``WATCHER_TICK_SLEEP_SECONDS`` between ticks, so an idle vault was rescanned
end to end forever (about one core on a 2-core guest). The loop now doubles its
sleep for every cycle that sees no change, up to ``WATCHER_IDLE_MAX_SLEEP_SECONDS``,
and returns to the base tick sleep as soon as a cycle detects a change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

import app.watcher.registry as registry
from tests.helpers.vault_settings import initialize_test_vault

pytestmark = pytest.mark.not_pg


def _write_config(path: Path) -> None:
    path.write_text(
        "watchers:\n"
        "  - name: panel\n"
        '    scope_glob: ""\n'
        "    debounce_ms: 0\n"
        "    rate_limit_per_min: 100000\n"
        "    backoff_seconds: 10\n"
        "    emit_event: true\n",
        encoding="utf-8",
    )


def _outbox_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_idle_watcher_blocks_between_polls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = tmp_path / "vault"
    initialize_test_vault(vault)
    note = vault / "notes" / "idle.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Idle\n\nfirst body\n", encoding="utf-8")
    outbox = tmp_path / "outbox.jsonl"

    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault))
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "0.5")
    monkeypatch.setenv("WATCHER_IDLE_MAX_SLEEP_SECONDS", "4")
    monkeypatch.setenv("WATCHER_DEBOUNCE_MS", "0")
    monkeypatch.setenv("WATCHER_RATE_LIMIT_PER_MIN", "100000")
    monkeypatch.setenv("WATCHER_SUMMARY_INTERVAL", "0")
    monkeypatch.setenv("WATCHER_HEARTBEAT_PATH", str(tmp_path / "watcher_heartbeat.json"))
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(outbox))
    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    cfg = registry.load_registry_config(config_path)
    assert cfg.tick_sleep_seconds == 0.5
    assert cfg.idle_max_sleep_seconds == 4.0

    sleeps: list[float] = []
    edit_after_sleep = 6
    emitted_before_edit: list[int] = []

    def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == edit_after_sleep:
            # The vault has been idle for several cycles; an edit now must be
            # detected on the very next cycle and reset the cadence.
            emitted_before_edit.append(len(_outbox_lines(outbox)))
            note.write_text("# Idle\n\nsecond body\n", encoding="utf-8")
            stat = note.stat()
            os.utime(note, (stat.st_atime, stat.st_mtime + 5))

    monkeypatch.setattr(registry.time, "sleep", _record_sleep)

    registry.run_registry_forever(config_path, max_ticks=10)

    # Every cycle blocks: no zero or sub-base sleep, the idle sleep grows and is
    # capped, and the edit returns the loop to the base tick sleep.
    # Cycle 1 observes the new note (base sleep); idle cycles then double the
    # sleep up to the cap; the edit made during the sixth sleep is seen on the
    # next cycle, which returns the loop to the base tick sleep.
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0, 0.5, 1.0, 2.0]
    assert min(sleeps) >= cfg.tick_sleep_seconds
    # Detection is unchanged: the edit made while idle is still emitted.
    assert len(_outbox_lines(outbox)) > emitted_before_edit[0]


def test_many_binding_watcher_backs_off_while_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    initialize_test_vault(vault)
    monkeypatch.setenv("PKM_SETTINGS_PROFILE", "lab")
    monkeypatch.setenv("WATCHER_ENABLE", "1")
    monkeypatch.setenv("WATCHER_VAULT_PATH", str(vault))
    monkeypatch.setenv("WATCHER_TICK_SLEEP_SECONDS", "1")
    monkeypatch.setenv("WATCHER_IDLE_MAX_SLEEP_SECONDS", "8")
    monkeypatch.setenv("WATCHER_HEARTBEAT_PATH", str(tmp_path / "watcher_heartbeat.json"))
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    config_path = tmp_path / "watchers.yaml"
    _write_config(config_path)

    cycles = iter([0, 0, 0, 0, 1, 0, 0])

    def _cycle(*_a: Any, **_k: Any) -> dict[str, dict[str, object]]:
        changed = next(cycles)
        return {
            "binding-a": {
                "binding_id": "binding-a",
                "watchers": {"panel": {"changed_in_tick": changed, "emitted_in_tick": changed}},
            }
        }

    sleeps: list[float] = []
    monkeypatch.setattr(registry, "_many_binding_watcher_supervisor", lambda: object())
    monkeypatch.setattr(registry, "_run_many_binding_watcher_cycle", _cycle)
    monkeypatch.setattr(registry, "_write_many_binding_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(registry.time, "sleep", lambda seconds: sleeps.append(seconds))

    registry.run_registry_forever(config_path, max_ticks=7)

    assert sleeps == [2.0, 4.0, 8.0, 8.0, 1.0, 2.0]
