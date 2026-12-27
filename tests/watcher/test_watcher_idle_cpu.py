"""Idle backoff for the production registry watcher loop (#6811).

``watcher run`` rescans the vault incrementally on every tick and used to sleep
only ``WATCHER_TICK_SLEEP_SECONDS`` between ticks, so an idle vault was rescanned
end to end forever (about one core on a 2-core guest). The loop now doubles its
sleep for every cycle that sees no change, up to ``WATCHER_IDLE_MAX_SLEEP_SECONDS``,
and returns to the base tick sleep as soon as a cycle detects a change.
"""

from __future__ import annotations

from app.cli.watcher import observed_ingest_payload

import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.watcher.registry as registry
from app.watcher.state import RegistryObservationStore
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


def _patch_registry_sleep(
    monkeypatch: pytest.MonkeyPatch,
    sleep: Callable[[float], None],
) -> None:
    """Record registry sleeps without patching process-global ``time.sleep``."""
    real_time = registry.time
    monkeypatch.setattr(
        registry,
        "time",
        SimpleNamespace(time=real_time.time, monotonic=real_time.monotonic, sleep=sleep),
    )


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

    _patch_registry_sleep(monkeypatch, _record_sleep)
    # The independent daily briefing tick writes today's briefing after the
    # initial watcher scan; keep it outside this watcher-backoff scenario.
    monkeypatch.setattr(registry, "_run_briefing_tick", lambda *_a, **_k: {})
    registry.run_registry_forever(config_path, max_ticks=10, ingest_changed_payload=observed_ingest_payload())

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
    _patch_registry_sleep(monkeypatch, lambda seconds: sleeps.append(seconds))

    registry.run_registry_forever(config_path, max_ticks=7, ingest_changed_payload=observed_ingest_payload())

    assert sleeps == [2.0, 4.0, 8.0, 8.0, 1.0, 2.0]


def _drain_scan(vault: Path, cache: registry.DirectoryCache, on_file: Any = None) -> set[str]:
    state = registry.WatcherState()
    roots = registry._normalized_scan_roots(vault, [vault], state=state)
    registry._begin_or_resume_scan(state, vault_root=vault, scan_roots=roots, scope_glob="**/*.md")
    seen: set[str] = set()
    while True:
        entry, complete = registry._next_incremental_markdown(
            vault_root=vault,
            scan_roots=roots,
            scope_glob="**/*.md",
            state=state,
            summary={},
            deadline=float("inf"),
            directory_cache=cache,
        )
        if entry is not None:
            seen.add(entry[0].as_posix())
            if on_file is not None:
                on_file(entry[0])
        if complete:
            return seen


def test_idle_scan_resolves_directories_not_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = (tmp_path / "vault").resolve()
    initialize_test_vault(vault)
    notes = vault / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    for index in range(50):
        (notes / f"n{index:02}.md").write_text("body\n", encoding="utf-8")
    companions = vault / "_system" / "companions"
    companions.mkdir(parents=True, exist_ok=True)
    (companions / "c.md").write_text("companion\n", encoding="utf-8")
    nested = vault / "nested"
    (nested / "settings").mkdir(parents=True)
    (nested / "settings" / "vault.md").write_text("marker\n", encoding="utf-8")
    (nested / "inner.md").write_text("nested\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    (notes / "to-companion.md").symlink_to(companions / "c.md")
    (notes / "to-nested.md").symlink_to(nested / "inner.md")
    (notes / "to-outside.md").symlink_to(outside)
    (notes / "to-note.md").symlink_to(notes / "n00.md")

    checked: list[Path] = []
    real_check = registry.is_companion_path

    def _count(path: Path, *args: Any, **kwargs: Any) -> bool:
        checked.append(path)
        return real_check(path, *args, **kwargs)

    monkeypatch.setattr(registry, "is_companion_path", _count)
    cache: registry.DirectoryCache = {}

    seen = {path for path in _drain_scan(vault, cache) if path.startswith(("notes/", "nested/", "_system/"))}

    # Same boundary as before: only the symlink to an ordinary note is followed.
    assert seen == {f"notes/n{index:02}.md" for index in range(50)} | {"notes/to-note.md"}
    # The path chain is resolved per directory and per symlink, never per regular file.
    assert not [path for path in checked if path.name.startswith("n") and path.suffix == ".md"]
    assert checked.count(notes) == 1


def test_directory_replaced_during_scan_is_validated_again(tmp_path: Path) -> None:
    vault = (tmp_path / "vault").resolve()
    initialize_test_vault(vault)
    notes = vault / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    for name in ("a.md", "b.md"):
        (notes / name).write_text("body\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.md").write_text("outside\n", encoding="utf-8")

    def _swap(rel: Path) -> None:
        if rel.as_posix() == "notes/a.md":
            notes.rename(tmp_path / "moved")
            notes.symlink_to(outside, target_is_directory=True)

    seen = _drain_scan(vault, {}, on_file=_swap)

    assert "notes/a.md" in seen
    assert "notes/b.md" not in seen


def test_scan_reads_observations_through_one_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RegistryObservationStore(tmp_path / "observations.sqlite3")
    store.initialize_identity("vault-a")
    store.put("a.md", {"hash": "old"}, generation=1)
    state = registry.WatcherState(_observation_store=store, observation_identity="vault-a")
    opened: list[int] = []
    original = store._connect

    def _counting() -> Any:
        opened.append(1)
        return original()

    monkeypatch.setattr(store, "_connect", _counting)
    with state.reading_observations():
        for _ in range(20):
            assert state.file_entry("a.md") == {"hash": "old"}
        assert len(opened) == 1
        # A commit from another connection is visible to the open scan pass.
        RegistryObservationStore(store.path).put("a.md", {"hash": "new"}, generation=2)
        assert state.file_entry("a.md") == {"hash": "new"}
        RegistryObservationStore(store.path).apply({}, (), active_identity="vault-b")
        assert state.file_entry("a.md") is None
    assert store._reader is None
