from __future__ import annotations

from pathlib import Path
from typing import Any

import os

from app.outbox.durable import (
    JsonlOutboxCorruptionError,
    append_jsonl_record,
    append_jsonl_outbox_event,
    derive_idempotency_key,
    iter_jsonl_outbox_records,
    read_jsonl_outbox_records,
)
from app.settings.watcher_settings import load_watcher_settings


def default_outbox_path() -> Path:
    peek = getattr(INDEX_OUTBOX_PATH, "peek", None)
    if callable(peek):
        return peek()
    return Path(INDEX_OUTBOX_PATH)


def _try_writable_path(path: Path) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    try:
        with path.open("a", encoding="utf-8"):
            pass
        return True
    except OSError:
        return False


def _build_candidate_list(env_value: str | None) -> list[Path]:
    values: list[Path] = []
    if env_value and env_value.strip():
        values.append(Path(env_value).expanduser())
    values.append(load_watcher_settings().paths.index_outbox)
    return values


class _DynamicIndexOutboxPath:
    def __init__(self) -> None:
        self._cache_env: str | None = None
        self._cache_path: Path | None = None

    def _resolve(self, env_value: str | None) -> Path:
        for candidate in _build_candidate_list(env_value):
            if _try_writable_path(candidate):
                return candidate
        raise RuntimeError("Could not resolve a writable INDEX_OUTBOX_PATH")

    def current(self) -> Path:
        env_value = os.environ.get("INDEX_OUTBOX_PATH")
        env_key = env_value.strip() if env_value else ""
        if env_key == self._cache_env and self._cache_path is not None:
            return self._cache_path
        path = self._resolve(env_value)
        self._cache_env = env_key
        self._cache_path = path
        return path

    def peek(self) -> Path:
        """Resolve the configured path without creating or opening anything."""
        env_value = os.environ.get("INDEX_OUTBOX_PATH")
        if env_value and env_value.strip():
            return Path(env_value).expanduser()
        return load_watcher_settings().paths.index_outbox

    def __getattr__(self, name: str):
        return getattr(self.current(), name)

    def __fspath__(self) -> str:
        return str(self.current())

    def __str__(self) -> str:
        return str(self.current())


INDEX_OUTBOX_PATH = _DynamicIndexOutboxPath()


def get_index_outbox_path() -> Path:
    return Path(INDEX_OUTBOX_PATH)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return read_jsonl_outbox_records(path, read_only=True)


def append_diagnostic_record(
    path: Path, record: dict[str, Any], *, require_event_id: bool = False
) -> bool:
    """Append one audit record without giving the diagnostic sink queue authority."""

    return append_jsonl_record(path, record, require_event_id=require_event_id)


def diagnostic_records(path: Path, *, read_only: bool = True) -> list[dict[str, Any]]:
    """Read audit records through the diagnostic adapter only."""

    return read_jsonl_outbox_records(path, read_only=read_only)


def read_outbox(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or default_outbox_path()
    return read_jsonl(target.expanduser())


def _timestamp(rec: dict[str, Any]) -> str:
    return str(rec.get("timestamp") or rec.get("created_at") or "").strip()


def _trace_id(rec: dict[str, Any]) -> str:
    return str(rec.get("trace_id") or "").strip()


def _event_name(rec: dict[str, Any]) -> str:
    return str(rec.get("event") or rec.get("event_type") or "").strip()


def _stage(event: str) -> str:
    if not event:
        return "unknown"
    return event.split(".", 1)[0]


def _pick_trace_id(rows: list[dict[str, Any]], trace_id: str, latest: bool) -> str:
    if trace_id:
        return trace_id
    if not latest:
        return ""
    for rec in reversed(rows):
        tid = _trace_id(rec)
        if tid:
            return tid
    return ""


def _build_story(rows: list[dict[str, Any]], trace_id: str) -> dict[str, Any]:
    filtered = [r for r in rows if _trace_id(r) == trace_id] if trace_id else []
    events: list[dict[str, Any]] = []
    stages: list[str] = []
    for r in filtered:
        ev = _event_name(r)
        st = _stage(ev)
        if st not in stages:
            stages.append(st)
        events.append(
            {
                "event": ev,
                "timestamp": _timestamp(r),
                "source": r.get("source"),
                "event_id": r.get("event_id"),
                "stage": st,
            }
        )
    first_ts = events[0]["timestamp"] if events else ""
    last_ts = events[-1]["timestamp"] if events else ""
    return {
        "trace_id": trace_id,
        "count": len(events),
        "stages": stages,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "events": events,
    }


def latest_trace_story(rows: list[dict[str, Any]]) -> dict[str, Any]:
    trace_id = _pick_trace_id(rows, trace_id="", latest=True)
    if not trace_id:
        return {}
    return _build_story(rows, trace_id)


def normalize_timestamp(record: dict[str, Any]) -> str:
    return _timestamp(record)


def event_name(record: dict[str, Any]) -> str:
    return _event_name(record)


__all__ = [
    "INDEX_OUTBOX_PATH",
    "JsonlOutboxCorruptionError",
    "append_diagnostic_record",
    "append_jsonl_record",
    "append_jsonl_outbox_event",
    "derive_idempotency_key",
    "diagnostic_records",
    "default_outbox_path",
    "get_index_outbox_path",
    "iter_jsonl_outbox_records",
    "read_jsonl",
    "read_jsonl_outbox_records",
    "read_outbox",
    "latest_trace_story",
    "normalize_timestamp",
    "event_name",
]
