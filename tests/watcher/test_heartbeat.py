from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.vault.paths import get_vault_inbox_dir_rel
from app.watcher.heartbeat import write_registry_heartbeat, write_runtime_heartbeat


def test_runtime_heartbeat_writes_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "watcher_heartbeat.json"
    monkeypatch.setenv("WATCHER_HEARTBEAT_PATH", str(target))

    path = write_runtime_heartbeat(ticks=5, changed=2, errors=0)

    assert path == target
    assert target.exists(), "heartbeat file should be created"

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload.get("ticks") == 5
    assert payload.get("changed") == 2
    assert payload.get("errors") == 0
    assert payload.get("status") == "running"
    assert "ts" in payload
    assert "pid" in payload


def test_registry_heartbeat_includes_watchers(tmp_path: Path) -> None:
    target = tmp_path / "watcher_registry.json"
    scope_glob = f"{get_vault_inbox_dir_rel(tmp_path)}/**"
    watchers = {
        "panel": {
            "ticks_total": 4,
            "changed_total": 2,
            "emitted_total": 1,
            "errors_total": 0,
            "scope_glob": scope_glob,
        },
        "ingest": {
            "ticks_total": 3,
            "changed_total": 1,
            "emitted_total": 1,
            "errors_total": 0,
            "scope_glob": scope_glob,
        },
    }

    write_registry_heartbeat(
        path=target,
        status="running",
        watchers=watchers,
        outbox_path=tmp_path / "index-outbox.jsonl",
        now=123.0,
    )

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["ts"] == 123.0
    assert payload["status"] == "running"
    assert payload["watchers"]["panel"]["scope_glob"] == scope_glob
    assert payload["watchers"]["ingest"]["emitted_total"] == 1
    assert "pid" in payload


def test_reader_sees_complete_heartbeat_during_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    target = tmp_path / "heartbeat.json"
    target.write_text('{"ticks": 0}', encoding="utf-8")
    observed: list[str] = []
    original_open = Path.open
    original_replace = os.replace

    def observe_open(self: Path, mode: str = "r", *args: object, **kwargs: object):
        handle = original_open(self, mode, *args, **kwargs)
        if self == target and "w" in mode:
            observed.append(target.read_text(encoding="utf-8"))
        return handle

    def observe_replace(src: object, dst: object, *args: object, **kwargs: object):
        if Path(dst) == target:
            observed.append(target.read_text(encoding="utf-8"))
        result = original_replace(src, dst, *args, **kwargs)
        if Path(dst) == target:
            observed.append(target.read_text(encoding="utf-8"))
        return result

    monkeypatch.setattr(Path, "open", observe_open)
    monkeypatch.setattr(os, "replace", observe_replace)
    write_runtime_heartbeat(path=target, ticks=1, changed=0, errors=0)
    assert observed
    assert [json.loads(snapshot)["ticks"] for snapshot in observed] == [0, 1]


def test_concurrent_writers_publish_distinct_complete_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    target = tmp_path / "heartbeat.json"
    target.write_text('{"ticks": 0}', encoding="utf-8")
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    sources: list[Path] = []
    original_replace = os.replace

    def publish(src: object, dst: object) -> None:
        source = Path(src)
        with lock:
            sources.append(source)
        assert json.loads(source.read_text(encoding="utf-8"))["ticks"] in (1, 2)
        assert source.stat().st_mode & 0o777 == 0o666
        barrier.wait()
        original_replace(src, dst)

    monkeypatch.setattr(os, "replace", publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(write_runtime_heartbeat, path=target, ticks=tick, changed=0, errors=0)
            for tick in (1, 2)
        ]
        for future in futures:
            future.result(timeout=10)
    assert len(set(sources)) == 2
    assert json.loads(target.read_text(encoding="utf-8"))["ticks"] in (1, 2)
    assert list(tmp_path.iterdir()) == [target]


def test_foreign_writable_target_in_sticky_directory_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import os
    import stat

    directory = tmp_path / "sticky"
    directory.mkdir()
    directory.chmod(0o1777)
    target = directory / "heartbeat.json"
    target.write_text('{"ticks": 0}', encoding="utf-8")
    target.chmod(0o666)

    def deny_foreign_replace(src: object, dst: object) -> None:
        # Model the kernel's sticky-directory check for a foreign-owned target.
        assert stat.S_IMODE(directory.stat().st_mode) & stat.S_ISVTX
        assert stat.S_IMODE(target.stat().st_mode) == 0o666
        raise PermissionError(13, "sticky directory: foreign-owned destination", str(dst))

    monkeypatch.setattr(os, "replace", deny_foreign_replace)
    write_runtime_heartbeat(path=target, ticks=1, changed=0, errors=0)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ticks": 0}
    assert list(directory.iterdir()) == [target]
    assert "self-heal FAILED" in caplog.text
