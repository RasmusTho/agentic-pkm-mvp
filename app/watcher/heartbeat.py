from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from app.settings.watcher_settings import load_watcher_settings

logger = logging.getLogger(__name__)

_DEFAULT_ENV = "WATCHER_HEARTBEAT_PATH"
DEFAULT_HEARTBEAT_PATH = load_watcher_settings().paths.watcher_heartbeat

# World-writable (rw-rw-rw-) so any future uid on a shared runtime-tmp volume
# (#3118) can truncate/overwrite this file without hitting the root-owned,
# owner-only-write default a bare `open(..., "w")` would otherwise leave
# behind. This does not by itself fix a file that is ALREADY root-owned with
# restrictive perms from a prior write context (see `_write_payload` self-heal
# below) — it prevents the *next* fresh write from recreating the same trap.
_HEARTBEAT_FILE_MODE = 0o666
_STOP_REASON_MAX_CHARS = 500


def resolve_heartbeat_path(env_get: Callable[[str], str | None] | None = None) -> Path:
    getter = env_get or os.getenv
    raw = getter(_DEFAULT_ENV)
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return load_watcher_settings().paths.watcher_heartbeat


def _write_payload(path: Path, payload: dict[str, object]) -> None:
    """Publish a complete heartbeat by replacing a same-directory temporary file.

    Each writer owns a unique temporary file. Readers opening the destination
    see the old or the new inode, including while another writer publishes.
    The replacement is world-writable for shared runtime volumes (#3118).

    Replacement can repair a restrictive old file when directory permissions
    permit it. In a sticky directory a foreign-owned destination cannot be
    replaced by an unprivileged non-owner, even if its mode is 0666. Preserve
    the old file and report that case; an operator must repair ownership or
    directory permissions. Never unlink the destination or truncate it as a
    fallback, since either would break atomic publication.
    """
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            restrictive = not (path.stat().st_mode & 0o222)
        except OSError:
            restrictive = False

        encoded = json.dumps(payload, ensure_ascii=False)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fchmod(handle.fileno(), _HEARTBEAT_FILE_MODE)

        os.replace(temporary, path)
        temporary = None
        if restrictive:
            logger.info("heartbeat self-heal succeeded for %s", path)
    except PermissionError:
        logger.error(
            "heartbeat self-heal FAILED for %s — check directory permissions and "
            "ownership (a foreign-owned file in a sticky directory requires "
            "an out-of-band ownership or directory repair, #3118)",
            path,
            exc_info=True,
        )
    except Exception:
        logger.error("heartbeat write failed for %s", path, exc_info=True)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning("heartbeat temporary file cleanup failed for %s", temporary, exc_info=True)


def read_stop_reason(stop_file: Path) -> str | None:
    """Return why the watcher is paused, from the first line of its stop file.

    The kill switch records its reason there. An empty or unreadable file still
    pauses the watcher, so a missing reason is ``None`` and never an error.
    """
    try:
        with stop_file.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.readline(_STOP_REASON_MAX_CHARS).strip() or None
    except OSError:
        return None


def write_heartbeat(
    *,
    path: Path,
    vault_path: Path,
    scope_glob: str,
    outbox_path: Path,
    ticks_total: int,
    errors_total: int,
    paused: bool,
    stop_reason: str | None = None,
    now: float | None = None,
) -> None:
    timestamp = now if now is not None else time.time()
    payload = {
        "ts": timestamp,
        "pid": os.getpid(),
        "paused": paused,
        "vault_path": str(vault_path),
        "scope_glob": scope_glob,
        "outbox_path": str(outbox_path),
        "ticks_total": ticks_total,
        "errors_total": errors_total,
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    _write_payload(path, payload)


def write_runtime_heartbeat(
    *,
    path: Path | None = None,
    ticks: int,
    changed: int,
    errors: int,
    status: str = "running",
    now: float | None = None,
) -> None:
    resolved = path or resolve_heartbeat_path()
    timestamp = now if now is not None else time.time()
    payload = {
        "ts": timestamp,
        "pid": os.getpid(),
        "status": status,
        "ticks": ticks,
        "changed": changed,
        "errors": errors,
    }
    _write_payload(resolved, payload)
    return resolved


def write_registry_heartbeat(
    *,
    path: Path,
    status: str,
    watchers: Mapping[str, Mapping[str, object]],
    outbox_path: Path | None = None,
    vault_path: Path | None = None,
    config_path: Path | None = None,
    paused: bool | None = None,
    stop_reason: str | None = None,
    enqueue_failures_total: int | None = None,
    now: float | None = None,
) -> None:
    timestamp = now if now is not None else time.time()
    payload: dict[str, object] = {
        "ts": timestamp,
        "pid": os.getpid(),
        "status": status,
        "watchers": {name: dict(stats) for name, stats in watchers.items()},
    }
    if outbox_path is not None:
        payload["outbox_path"] = str(outbox_path)
    if vault_path is not None:
        payload["vault_path"] = str(vault_path)
    if config_path is not None:
        payload["config_path"] = str(config_path)
    if paused is not None:
        payload["paused"] = paused
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    if enqueue_failures_total is not None:
        payload["enqueue_failures_total"] = enqueue_failures_total
    _write_payload(path, payload)


__all__ = [
    "DEFAULT_HEARTBEAT_PATH",
    "read_stop_reason",
    "resolve_heartbeat_path",
    "write_heartbeat",
    "write_runtime_heartbeat",
    "write_registry_heartbeat",
]
