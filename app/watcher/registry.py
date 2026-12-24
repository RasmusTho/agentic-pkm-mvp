from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import stat as stat_module
import time
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import timezone, datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

import yaml

from app.agents.panel.agent import handle_note_update
from app.agents.panel.writeback import upsert_executed_ids
from app.config.database import explicit_runtime_database_url
from app.agents.panel_agent.policy import (
    watcher_panel_candidate_for_path,
    watcher_panel_writeback_allowed,
)
from app.events.schema import OutboxEvent
from app.events.types import INGEST_VAULT_CHANGED, PANEL_SCAN_REQUESTED
from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.multiwriter import is_conflict_artifact
from app.knowledge.write_ops import read_note_text_with_version
from app.knowledge.write_ops import write_note_from_absolute
from app.objects import resolve_canonical_object_id
from app.services.companion_note import is_companion_path
from app.services.note_uuid import ensure_note_uuid
from app.services.outbox import (
    EVENT_ID_FINGERPRINT,
    append_jsonl_outbox_event,
    derive_idempotency_key,
    insert_object_and_outbox,
    payload_fingerprint,
    write_outbox_event,
)
from app.settings.env_defaults import env_str
from app.settings.locations import LEGACY_COMPILED_DIR
from app.settings.panel_actions import PanelActionMapping, load_panel_action_mappings
from app.settings.tiering import resolve_dev_lab_env_typed, resolve_dev_lab_env_value
from app.settings.watcher_settings import load_watcher_settings, resolve_auto_exec_enabled
from app.vault.manager import VaultContext, VaultManager, nearest_enclosing_vault_root
from app.vault.manager import iter_vault_markdown_files
from app.vault.paths import resolve_vault_system_dir_rel_or_default
from app.vault.layout import load_layout
from app.watcher.events import append_tick_record, emit_watcher_run_event
from app.watcher.heartbeat import (
    read_stop_reason,
    resolve_heartbeat_path,
    write_registry_heartbeat,
)
from app.watcher.scope import derive_scope_roots, matches_scope
from app.watcher.settings_delta import (
    SETTINGS_SOURCE_DIR_NAME,
    handle_settings_detected_delta,
    handle_settings_source_delta,
    is_settings_control_path,
    is_runtime_gating_owner_path,
    is_settings_source_path,
    settings_delta_state_values,
)
from app.instance.errors import RegistryError
from app.instance.settings_rebind import compatibility_ingress_window
from app.watcher.settings_rebind import DormantSettingsRebindReconciler
from app.watcher.state import WatcherState
from scripts.yaml_roundtrip import load_frontmatter

_TRUE_VALUES = {"1", "true", "yes", "on"}

DEFAULT_SCOPE_GLOB = "*.md,**/*.md"
DEFAULT_REGISTRY_CONFIG_PATH = Path("configs/watchers.yaml")

MIN_TICK_SLEEP_SECONDS = 0.05
# Idle backoff (#6811): every tick rescans the vault incrementally, so a fixed short
# sleep keeps an idle watcher busy forever. A cycle that sees no change doubles the
# next sleep up to this cap; the first cycle with a change, emit or bad tick resets
# it to ``tick_sleep_seconds``. Detection is unchanged; only idle cadence slows.
DEFAULT_IDLE_MAX_TICK_SLEEP_SECONDS = 10.0
BRIEFING_TICK_INTERVAL_SECONDS = 15 * 60
# YSS-06 (#3921). The sub-tick fires often; per-source due-times decide the
# actual polls, so this is a ceiling on scheduler wake-ups, not a poll rate.
YOUTUBE_SYNC_TICK_INTERVAL_SECONDS = 60

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChangedEntry:
    rel_path: Path
    mtime: float
    digest: str


def _detect_inbox_dir(vault_root: Path) -> str:
    env_value = os.getenv("VAULT_INBOX_DIR_REL")
    if env_value:
        return env_value
    if not vault_root.exists():
        raise FileNotFoundError(f"Vault root not found: {vault_root}")
    layout = load_layout(vault_root)
    return layout.inbox_folder


def _resolve_scope_glob(vault_root: Path) -> tuple[str, str, str]:
    """Resolve watcher scope_glob with explicit provenance.

    Returns: (scope_glob, scope_source, inbox_source)
    - scope_source: env | default
    - inbox_source: unused (kept for backwards-compatible logs/tests)
    """

    scope_env = (os.getenv("WATCHER_SCOPE_GLOB") or "").strip()
    if scope_env:
        return scope_env, "env:WATCHER_SCOPE_GLOB", ""

    del vault_root
    return DEFAULT_SCOPE_GLOB, "default:vaultwide", ""


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _hash_file(path: Path) -> tuple[str, int] | None:
    try:
        data = path.read_bytes()
    except Exception:
        return None
    return hashlib.sha256(data).hexdigest(), len(data)


@dataclass(frozen=True)
class RegistryIngestObservation:
    """One complete, private ordinary-registry source observation."""

    path: Path
    relative_path: Path
    mtime: float
    content_hash: str
    watcher: str


def _vault_changed_payload_fields(
    *, vault_root: Path, relative_path: Path, mtime: float,
    content_hash: str | None, watcher: str,
) -> dict[str, object]:
    return {
        "vault_path": str(vault_root / relative_path),
        "relative_path": str(relative_path),
        "mtime": mtime,
        "hash": content_hash,
        "watcher": watcher,
    }


def ingest_vault_changed_payload(
    *, vault_root: Path, relative_path: Path, mtime: float,
    content_hash: str | None, watcher: str,
    fingerprint: Callable[[bytes], str] | None = None,
) -> dict[str, object]:
    """Build the canonical registry watcher payload without emitting it."""
    if fingerprint is None:
        raise RuntimeError("Watcher commitment fingerprint interpretation is required.")
    payload = _vault_changed_payload_fields(
        vault_root=vault_root, relative_path=relative_path, mtime=mtime,
        content_hash=content_hash, watcher=watcher,
    )
    # Bind the semantic state to the exact observed bytes. A concurrent edit
    # leaves legacy hash evidence only; it must never stamp another version's state.
    try:
        data = (vault_root / relative_path).read_bytes()
        if content_hash and hashlib.sha256(data).hexdigest() == content_hash:
            payload["extensions"] = {"episode_debrief_content_fingerprint": fingerprint(data)}
    except (OSError, UnicodeError, ValueError):
        pass
    return payload


def _matches_scope(rel_path: Path, scope_glob: str) -> bool:
    return matches_scope(rel_path, scope_glob)


def _derive_scan_root(vault_root: Path, scope_glob: str) -> Path:
    return derive_scope_roots(vault_root, scope_glob)[0]


def registry_scan_roots(vault_root: Path, scope_glob: str) -> list[Path]:
    roots = derive_scope_roots(vault_root, scope_glob)
    for name in (SETTINGS_SOURCE_DIR_NAME, LEGACY_COMPILED_DIR.name):
        source_root = vault_root / name
        if source_root.exists():
            roots = [*roots, source_root]
    return roots


def _scan_markdown_many(
    vault_root: Path,
    scan_roots: Iterable[Path],
    scope_glob: str,
    *,
    summary: dict[str, object] | None = None,
) -> Iterable[tuple[Path, float, Path]]:
    if summary is None:
        summary = {}
    seen: set[Path] = set()
    system_dir = resolve_vault_system_dir_rel_or_default(vault_root)

    def _iter_paths() -> Iterable[Path]:
        for scan_root in scan_roots:
            try:
                yield from iter_vault_markdown_files(
                    vault_root, subtree_root=scan_root, include_settings=True
                )
            except OSError:
                _mark_scan_incomplete(summary, reason="traversal")

    for path in _iter_paths():
        try:
            rel = path.relative_to(vault_root)
        except Exception:
            _mark_scan_incomplete(summary, reason="relative_path")
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        if is_companion_path(path, vault_root, configured_system_dir=system_dir):
            continue
        # Settings sources are a runtime control surface, not ordinary
        # watcher content.  Always include them even when a user narrows
        # the note scope, otherwise an edit silently cannot take effect.
        if rel in seen or (
            not _matches_scope(rel, scope_glob) and not is_settings_source_path(rel)
        ):
            continue
        try:
            mtime = path.stat().st_mtime
        except Exception:
            _mark_scan_incomplete(summary, reason="stat")
            continue
        seen.add(rel)
        yield rel, mtime, path


def _mark_scan_incomplete(
    summary: dict[str, object],
    *,
    reason: str,
) -> None:
    summary["scan_complete"] = False
    summary["scan_errors_in_tick"] = int(summary.get("scan_errors_in_tick", 0)) + 1
    if "scan_incomplete_reason" not in summary:
        summary["scan_incomplete_reason"] = reason


def _now_iso_from_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def write_tick_diagnostics(
    tick_log_path: Path,
    summary: dict[str, object],
    scan_root: Path | None,
    watcher_name: str,
    *,
    scope_glob: str = "",
) -> None:
    payload: dict[str, object | None] = {
        "timestamp": summary.get("tick_start_ts") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "watcher_name": watcher_name,
        "scope_glob": summary.get("scope_glob") or scope_glob,
        "scan_root": str(scan_root) if scan_root is not None else None,
        "scanned_files": summary.get("scanned_files", summary.get("changed", 0)),
        "hashed_files": summary.get("hashed_files", 0),
        "bytes_read": summary.get("bytes_read", 0),
        "changed_files": summary.get("changed_in_tick", summary.get("changed", 0)),
        "emitted_events": summary.get("emitted_in_tick", 0),
        "elapsed_ms": summary.get("tick_ms"),
        "panel_candidates": summary.get("panel_candidates", 0),
        "panel_skipped_policy": summary.get("panel_skipped_policy", 0),
        "panel_skipped_auto_exec": summary.get("panel_skipped_auto_exec", 0),
        "bad_tick": summary.get("bad_tick", False),
        "bad_reason": summary.get("bad_tick_reason"),
        "scan_complete": summary.get("scan_complete"),
        "scan_errors_in_tick": summary.get("scan_errors_in_tick", 0),
        "scan_incomplete_reason": summary.get("scan_incomplete_reason"),
        "chosen_sleep_seconds": summary.get("chosen_sleep_seconds"),
        "kill_switch": summary.get("kill_switch", False),
        "thresholds": summary.get("thresholds"),
        "stop_reason": summary.get("stop_reason"),
    }
    try:
        append_tick_record(tick_log_path, payload)
    except Exception:
        return


def _log_tick_diagnostics_registry(
    cfg: RegistryConfig,
    summary: dict[str, object],
    scan_root: Path | None,
    watcher_name: str,
) -> None:
    write_tick_diagnostics(
        cfg.tick_log_path,
        summary,
        scan_root,
        watcher_name,
        scope_glob=cfg.scope_glob,
    )


def _trip_stop_file(cfg: RegistryConfig, summary: dict[str, object]) -> None:
    msg = (
        "WATCHER_STOP_TRIPPED: "
        f"scanned={summary.get('scanned_files')} bytes={summary.get('bytes_read')}"
        f" emit={summary.get('emitted_in_tick')} thresholds="
        f"scanned={cfg.max_scanned_files_per_tick} bytes={cfg.max_bytes_read_per_tick}"
        f" elapsed={cfg.max_elapsed_ms_per_tick} bad_ticks={cfg.max_bad_ticks}"
    )
    if not cfg.stop_file.exists():
        print(msg)
        cfg.stop_file.parent.mkdir(parents=True, exist_ok=True)
        cfg.stop_file.write_text(msg + "\n", encoding="utf-8")
    summary["stop_reason"] = msg


def _apply_guardrails_registry(cfg: RegistryConfig, state: WatcherState, summary: dict[str, object]) -> None:
    thresholds = {
        "max_scanned_files_per_tick": cfg.max_scanned_files_per_tick,
        "max_bytes_read_per_tick": cfg.max_bytes_read_per_tick,
        "max_elapsed_ms_per_tick": cfg.max_elapsed_ms_per_tick,
        "max_bad_ticks": cfg.max_bad_ticks,
        "bad_tick_backoff_seconds": cfg.bad_tick_backoff_seconds,
    }
    summary["thresholds"] = thresholds
    errors = int(summary.get("errors_in_tick", 0))
    scan_generation_had_error = bool(
        summary.get("scan_generation_had_error", state.scan_generation_had_error)
    )
    scan_in_progress = bool(summary.get("scan_in_progress", state.scan_in_progress))
    progress = int(summary.get("scan_progress_entries", 0))
    bad_reason: str | None = None
    if errors:
        bad_reason = "errors"
    elif scan_in_progress and progress <= 0:
        bad_reason = "no_progress"
    if bad_reason:
        state.bad_ticks += 1
        summary["bad_tick"] = True
        summary["bad_tick_reason"] = bad_reason
        sleep_seconds = cfg.tick_sleep_seconds + cfg.bad_tick_backoff_seconds * state.bad_ticks
        summary["chosen_sleep_seconds"] = sleep_seconds
        state.dynamic_sleep_seconds = sleep_seconds
        if state.bad_ticks >= cfg.max_bad_ticks:
            summary["stop_tripped"] = True
            _trip_stop_file(cfg, summary)
        state.observation_status = "degraded"
    else:
        state.bad_ticks = 0
        summary["bad_tick"] = False
        summary["bad_tick_reason"] = None
        state.dynamic_sleep_seconds = None
        summary["chosen_sleep_seconds"] = cfg.tick_sleep_seconds
        state.observation_status = (
            "degraded"
            if scan_generation_had_error
            else "catch-up"
            if scan_in_progress
            else "healthy-idle"
        )
    summary["observation_status"] = state.observation_status


def _finalize_spec_tick(
    cfg: RegistryConfig,
    state: WatcherState,
    summary: dict[str, object],
    tick_start: float,
    scan_root: Path | None,
    watcher_name: str,
) -> dict[str, object]:
    if "tick_ms" not in summary:
        summary["tick_ms"] = max(int((time.time() - tick_start) * 1000), 0)
    summary["elapsed_ms"] = summary["tick_ms"]
    summary.setdefault("tick_start_ts", _now_iso_from_timestamp(tick_start))
    summary.setdefault("chosen_sleep_seconds", state.dynamic_sleep_seconds or cfg.tick_sleep_seconds)
    summary.setdefault("scan_in_progress", state.scan_in_progress)
    summary.setdefault("continuation_reason", state.continuation_reason)
    if bool(summary.get("kill_switch")) or bool(summary.get("backoff_active")):
        state.observation_status = "degraded"
    if state.scope_status != "ok":
        state.observation_status = "degraded"
    if state.checkpoint_load_error:
        state.observation_status = "degraded"
    summary.setdefault("observation_status", state.observation_status)
    try:
        _log_tick_diagnostics_registry(cfg, summary, scan_root, watcher_name)
        _emit_registry_watcher_run_event(cfg, summary, watcher_name)
    finally:
        state.save(_state_path(cfg.state_dir, watcher_name))
    return summary


@contextmanager
def _registry_writer_lock(state_dir: Path) -> Iterator[None]:
    """Serialize registry entrypoints that share checkpoint/sidecar state."""

    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".registry-writer.lock"
    with lock_path.open("a+") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"registry writer already active for state directory: {state_dir}"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _single_registry_writer(func: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(func)
    def locked_entrypoint(config_path: Path, *args: Any, **kwargs: Any) -> Any:
        cfg = load_registry_config(config_path)
        with _registry_writer_lock(cfg.state_dir):
            return func(config_path, *args, _loaded_config=cfg, **kwargs)

    return locked_entrypoint


@contextmanager
def _compatibility_watcher_window(
    reconciler: DormantSettingsRebindReconciler | None,
    *,
    read_only: bool = False,
) -> Iterator[None]:
    """Fence the complete watcher tick against foreground compatibility commit."""

    if reconciler is None:
        yield
        return
    with compatibility_ingress_window(reconciler.registry, read_only=read_only):
        yield


def _emit_registry_watcher_run_event(
    cfg: RegistryConfig,
    summary: dict[str, object],
    watcher_name: str,
) -> None:
    """Emit a watcher.run event to the DEDICATED telemetry log.

    NOTE: uses cfg.watcher_run_log (not cfg.outbox_path / index-outbox.jsonl).
    Per-tick watcher.run writes must not land in the index/embedding audit sink.
    """
    try:
        run_summary = {
            "changed": summary.get("changed_in_tick", 0),
            "ingest_attempted": summary.get("ingest_attempted", 0),
            "ingested": summary.get("ingested", 0),
            "panel_candidates": summary.get("panel_candidates", 0),
            "panel_runs": summary.get("panel_runs_in_tick", 0),
            "panel_promotions": 0,
            "panel_skipped_policy": summary.get("panel_skipped_policy", 0),
            "panel_skipped_limit": 0,
            "panel_skipped_auto_exec": summary.get("panel_skipped_auto_exec", 0),
            "errors": summary.get("errors_in_tick", 0),
            "dry_run": False,
            "limit_exceeded": bool(summary.get("stop_tripped")),
            "snapshot_path": "",
            "vault_root": str(cfg.vault_path),
        }
        emit_watcher_run_event(
            run_summary,
            vault_root=cfg.vault_path,
            snapshot_path=None,
            telemetry_log_path=cfg.watcher_run_log,
            trigger=f"registry:{watcher_name}",
        )
    except Exception:
        pass


def _write_jsonl_event(event: OutboxEvent, outbox_path: Path) -> None:
    append_jsonl_outbox_event(outbox_path, event, default_source="watcher.registry")


def _write_markdown_if_changed(
    note_path: Path,
    original: str,
    updated: str,
    *,
    expected_version: str,
    vault_root: Path,
) -> bool:
    if original == updated:
        return False
    try:
        rel_path = note_path.relative_to(vault_root)
    except ValueError:
        return False
    if not watcher_panel_writeback_allowed(rel_path, vault_root=vault_root):
        return False
    try:
        write_note_from_absolute(
            note_path,
            updated,
            vault_root=vault_root,
            action="panel watcher update",
            expected_version=expected_version,
        )
        return True
    except KnowledgeWriteConflict as exc:
        if exc.receipt is not None and exc.receipt.outcome == "conflict_staged":
            return False
        raise


def _read_panel_note_with_retry(
    note_path: Path,
    *,
    attempts: int = 5,
    base_sleep: float = 0.2,
) -> tuple[str, str]:
    for attempt in range(attempts):
        try:
            return read_note_text_with_version(note_path)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.EPERM, errno.EACCES, errno.EROFS} and attempt + 1 < attempts:
                time.sleep(base_sleep * (2**attempt))
                continue
            raise
    raise FileNotFoundError(note_path)


def _ensure_panel_note_uuid_with_retry(
    note_path: Path,
    *,
    vault_root: Path,
    attempts: int = 5,
    base_sleep: float = 0.2,
) -> str:
    for attempt in range(attempts):
        try:
            return ensure_note_uuid(note_path, vault_root=vault_root)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.EPERM, errno.EACCES, errno.EROFS} and attempt + 1 < attempts:
                time.sleep(base_sleep * (2**attempt))
                continue
            raise
    raise FileNotFoundError(note_path)


def _process_panel_note(
    *,
    vault_root: Path,
    rel_path: Path,
    outbox_path: Path,
    state: WatcherState,
    action_mappings: Mapping[str, PanelActionMapping],
) -> int:
    note_path = vault_root / rel_path
    logger.info(
        "panel note start relative_path=%s note_path=%s",
        str(rel_path),
        str(note_path),
    )
    if not watcher_panel_writeback_allowed(rel_path, vault_root=vault_root):
        logger.info(
            "panel note skipped non-rewritten class relative_path=%s note_path=%s",
            str(rel_path),
            str(note_path),
        )
        return 0
    try:
        note_uuid = _ensure_panel_note_uuid_with_retry(note_path, vault_root=vault_root)
    except Exception as exc:
        state.errors += 1
        print(f"WARN: failed to ensure uuid for {note_path}: {exc}")
        return 0

    try:
        markdown, expected_version = _read_panel_note_with_retry(note_path)
    except Exception as exc:
        state.errors += 1
        print(f"WARN: failed to read panel note {note_path}: {exc}")
        return 0

    frontmatter, _ = load_frontmatter(markdown)
    note_title = frontmatter.get("title") if isinstance(frontmatter, dict) else None

    try:
        # Keep the retained frontmatter UUID as filesystem/companion identity,
        # but route every panel-store operation through canonical objects.id.
        canonical_note_id = resolve_canonical_object_id(note_uuid)
        result = handle_note_update(
            note_id=canonical_note_id,
            old_markdown=markdown,
            new_markdown=markdown,
            action_mappings=action_mappings,
            note_path=str(note_path),
            proactive_assist=True,
            persist_executed_ids=False,
        )
    except Exception as exc:
        state.errors += 1
        print(f"WARN: panel agent failed for {note_path}: {exc}")
        return 0

    if result.updated_markdown != markdown:
        try:
            wrote = _write_markdown_if_changed(
                note_path,
                markdown,
                result.updated_markdown,
                expected_version=expected_version,
                vault_root=vault_root,
            )
        except Exception as exc:
            state.errors += 1
            print(f"WARN: failed to write panel updates for {note_path}: {exc}")
            return 0
        if not wrote:
            state.errors += 1
            print(f"WARN: stale write prevented for {note_path}")
            return 0

    executed_action_ids = getattr(result, "executed_action_ids", [])
    if executed_action_ids:
        upsert_executed_ids(canonical_note_id, executed_action_ids)

    for event in result.events:
        try:
            write_outbox_event(
                event,
                idempotency_key=derive_idempotency_key(event.event, event.event_id, EVENT_ID_FINGERPRINT),
                producer="watcher.registry.panel_note_events",
            )
        except Exception:
            state.enqueue_failures_total += 1
            logger.exception(
                "watcher db outbox enqueue failed topic=%s trace_id=%s note_path=%s relative_path=%s",
                event.event,
                getattr(event, "trace_id", ""),
                str(note_path),
                str(rel_path),
            )
        try:
            _write_jsonl_event(event, outbox_path)
        except Exception as exc:
            print(f"WARN: failed to append JSONL outbox event {event.event}: {exc}")
    emitted_events = len(result.events)
    if emitted_events <= 0:
        logger.info(
            "panel note no events relative_path=%s note_path=%s note_uuid=%s",
            str(rel_path),
            str(note_path),
            note_uuid,
        )
        return 0
    logger.info(
        "panel note emitted relative_path=%s note_path=%s note_uuid=%s events=%s wrote_markdown=%s",
        str(rel_path),
        str(note_path),
        note_uuid,
        ",".join(getattr(event, "event", "") for event in result.events),
        result.updated_markdown != markdown,
    )
    return emitted_events



@dataclass
class WatcherSpec:
    name: str
    scope_glob: str
    debounce_ms: int
    rate_limit_per_min: int
    emit_event: str
    backoff_seconds: int = 10

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WatcherSpec":
        return cls(
            name=str(raw.get("name")),
            scope_glob=str(raw.get("scope_glob")),
            debounce_ms=int(raw.get("debounce_ms", 1000)),
            rate_limit_per_min=int(raw.get("rate_limit_per_min", 60)),
            emit_event=str(raw.get("emit_event", "ingest.vault.changed")),
            backoff_seconds=int(raw.get("backoff_seconds", 10)),
        )


@dataclass
class RegistryConfig:
    enable: bool
    outbox_path: Path
    vault_path: Path
    scope_glob: str
    debounce_ms: int
    rate_limit_per_min: int
    state_dir: Path
    heartbeat_path: Path
    config_path: Path
    summary_interval: int
    stop_file: Path
    tick_sleep_seconds: float
    tick_log_path: Path
    max_scanned_files_per_tick: int
    max_bytes_read_per_tick: int
    max_elapsed_ms_per_tick: int
    max_bad_ticks: int
    bad_tick_backoff_seconds: float
    specs: list[WatcherSpec]
    # Dedicated telemetry sink for watcher.run events — separate from
    # outbox_path (index-outbox.jsonl) so per-tick writes do not bloat it.
    watcher_run_log: Path = field(default_factory=lambda: Path("tmp/watcher_run.jsonl"))
    idle_max_sleep_seconds: float = DEFAULT_IDLE_MAX_TICK_SLEEP_SECONDS

    @classmethod
    def from_env(cls, specs: list[WatcherSpec], config_path: Path, *, read_only: bool = False) -> "RegistryConfig":
        from app.ingest.producer_policy import parse_producer_activation
        enable = parse_producer_activation(env_str("WATCHER_ENABLE"))
        vault_raw = (os.getenv("WATCHER_VAULT_PATH") or "").strip()
        if enable and not vault_raw:
            # No vault bound — idle until one is opened instead of raising
            # (#2005). The registry comes up disabled; each spec tick
            # short-circuits on `enable=False`.
            logger.info("watcher registry idling: WATCHER_ENABLE=1 but no vault bound")
            enable = False
        vault_path = Path(vault_raw or ".").expanduser()
        watcher_settings = load_watcher_settings(vault_path)
        state_dir = Path(os.getenv("WATCHER_STATE_DIR") or watcher_settings.paths.watcher_state.parent).expanduser()
        if enable:
            registry_value = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
            reconciler = (
                DormantSettingsRebindReconciler(
                    registry_path=Path(registry_value).expanduser(),
                    state_dir=state_dir,
                )
                if registry_value
                else None
            )
            # Configuration admission precedes the scan boundary. Fence its
            # identity-healing choice against foreground commits as well.
            with _compatibility_watcher_window(reconciler, read_only=read_only):
                observation_only = (
                    reconciler is not None
                    and reconciler.requires_observation_only_validation(
                        read_only=read_only,
                    )
                )
                if not _validate_registry_vault(
                    vault_path,
                    read_only=read_only,
                    heal_identity=not observation_only,
                ):
                    enable = False
        scope_glob, scope_source, inbox_source = _resolve_scope_glob(vault_path)
        logger.info(
            "watcher scope resolved vault_path=%s scope_glob=%s provenance=%s inbox_source=%s",
            vault_path,
            scope_glob,
            scope_source,
            inbox_source,
        )
        debounce_ms = resolve_dev_lab_env_typed(
            "WATCHER_DEBOUNCE_MS",
            default="1500",
            parser=_parse_int_factory(fallback=1500),
            logger=logger,
        )
        rate_limit_per_min = resolve_dev_lab_env_typed(
            "WATCHER_RATE_LIMIT_PER_MIN",
            default="30",
            parser=_parse_int_factory(fallback=30),
            logger=logger,
        )
        outbox_path = Path(os.getenv("INDEX_OUTBOX_PATH") or watcher_settings.paths.index_outbox)
        watcher_run_log = Path(os.getenv("WATCHER_RUN_LOG_PATH") or watcher_settings.paths.watcher_run_log)
        heartbeat_path = Path(os.getenv("WATCHER_HEARTBEAT_PATH", resolve_heartbeat_path()))
        summary_interval = _as_int(os.getenv("WATCHER_SUMMARY_INTERVAL"), fallback=60)
        stop_file = Path(os.getenv("WATCHER_STOP_FILE") or watcher_settings.paths.watcher_stop_file).expanduser()
        tick_sleep_raw = resolve_dev_lab_env_typed(
            "WATCHER_TICK_SLEEP_SECONDS",
            default="0.2",
            parser=_parse_float_factory(fallback=0.2),
            logger=logger,
        )
        tick_sleep_seconds = max(tick_sleep_raw, MIN_TICK_SLEEP_SECONDS)
        tick_log_env = os.getenv("WATCHER_TICK_LOG_PATH")
        tick_log_path = Path(tick_log_env).expanduser() if tick_log_env else watcher_settings.paths.watcher_tick_log
        max_scanned_files_per_tick = resolve_dev_lab_env_typed(
            "WATCHER_MAX_SCANNED_FILES_PER_TICK",
            default="500",
            parser=_parse_int_factory(fallback=500),
            logger=logger,
        )
        max_bytes_read_per_tick = resolve_dev_lab_env_typed(
            "WATCHER_MAX_BYTES_READ_PER_TICK",
            default="50000000",
            parser=_parse_int_factory(fallback=50_000_000),
            logger=logger,
        )
        max_elapsed_ms_per_tick = resolve_dev_lab_env_typed(
            "WATCHER_MAX_ELAPSED_MS_PER_TICK",
            default="2000",
            parser=_parse_int_factory(fallback=2000),
            logger=logger,
        )
        max_bad_ticks = resolve_dev_lab_env_typed(
            "WATCHER_MAX_BAD_TICKS",
            default="10",
            parser=_parse_int_factory(fallback=10),
            logger=logger,
        )
        bad_tick_backoff_seconds = resolve_dev_lab_env_typed(
            "WATCHER_BAD_TICK_BACKOFF_SECONDS",
            default="2.0",
            parser=_parse_float_factory(fallback=2.0),
            logger=logger,
        )
        idle_max_sleep_raw = resolve_dev_lab_env_typed(
            "WATCHER_IDLE_MAX_SLEEP_SECONDS",
            default=str(DEFAULT_IDLE_MAX_TICK_SLEEP_SECONDS),
            parser=_parse_float_factory(fallback=DEFAULT_IDLE_MAX_TICK_SLEEP_SECONDS),
            logger=logger,
        )
        idle_max_sleep_seconds = max(idle_max_sleep_raw, tick_sleep_seconds)

        for spec in specs:
            spec.scope_glob = scope_glob
            spec.debounce_ms = debounce_ms
            spec.rate_limit_per_min = rate_limit_per_min
        return cls(
            enable=enable,
            outbox_path=outbox_path,
            vault_path=vault_path,
            scope_glob=scope_glob,
            debounce_ms=debounce_ms,
            rate_limit_per_min=rate_limit_per_min,
            state_dir=state_dir,
            heartbeat_path=heartbeat_path,
            config_path=config_path,
            summary_interval=summary_interval,
            stop_file=stop_file,
            tick_sleep_seconds=tick_sleep_seconds,
            tick_log_path=tick_log_path.expanduser(),
            max_scanned_files_per_tick=max_scanned_files_per_tick,
            max_bytes_read_per_tick=max_bytes_read_per_tick,
            max_elapsed_ms_per_tick=max_elapsed_ms_per_tick,
            max_bad_ticks=max_bad_ticks,
            bad_tick_backoff_seconds=bad_tick_backoff_seconds,
            specs=specs,
            watcher_run_log=watcher_run_log,
            idle_max_sleep_seconds=idle_max_sleep_seconds,
        )


@dataclass(frozen=True)
class ScheduledFeatureOperations:
    """Feature-owned operations composed by the running watcher process."""

    briefing_tick: Callable[..., Any]
    youtube_sync_tick: Callable[..., Any]
    journal_review_tick: Callable[..., Any]
    ingest_changed_payload: Callable[..., dict[str, object]] | None = None


@dataclass
class WatcherSummary:
    ticks_run: int
    changed_detected: int
    emitted: int
    errors: int
    rate_limited: int
    backoff: bool
    tick_sleep: float


@dataclass
class WatcherTickResult:
    summary: WatcherSummary
    last_trace_id: str | None


@dataclass
class BriefingTickCadence:
    """Best-effort retry cadence; never the briefing generation truth."""

    last_attempt_at: float | None = None
    interval_seconds: float = BRIEFING_TICK_INTERVAL_SECONDS

    def claim_if_due(self, *, now: float) -> bool:
        if (
            self.last_attempt_at is not None
            and now - self.last_attempt_at < self.interval_seconds
        ):
            return False
        # Claim before composition so a failed write cannot create a tight
        # watcher retry loop. The dated note remains the idempotency truth.
        self.last_attempt_at = now
        return True


@dataclass
class SyncTickCadence:
    """Sparse cadence for the YouTube sync sub-tick (YSS-06, #3921)."""

    last_attempt_at: float | None = None
    interval_seconds: float = YOUTUBE_SYNC_TICK_INTERVAL_SECONDS

    def claim_if_due(self, *, now: float) -> bool:
        if (
            self.last_attempt_at is not None
            and now - self.last_attempt_at < self.interval_seconds
        ):
            return False
        # Claim before the run, exactly as the briefing cadence does: a failing
        # scheduler must not turn into a tight retry loop inside the watcher.
        self.last_attempt_at = now
        return True


def _expand_env_values(value: object) -> object:
    if isinstance(value, str):
        return os.path.expandvars(value)
    if isinstance(value, list):
        return [_expand_env_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env_values(val) for key, val in value.items()}
    return value


def load_registry_config(config_path: Path, *, read_only: bool = False) -> RegistryConfig:
    config_path = config_path.expanduser()
    if not config_path.exists():
        raise FileNotFoundError(f"watcher config not found: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    watchers_raw = raw.get("watchers") or []
    if not isinstance(watchers_raw, list):
        raise ValueError("watchers config must include a list of watchers")
    specs = [WatcherSpec.from_dict(_expand_env_values(entry or {})) for entry in watchers_raw]
    if not specs:
        raise ValueError("watchers config is empty")
    return RegistryConfig.from_env(specs, config_path=config_path, read_only=read_only)


def _adopt_idle_selected_binding(
    cfg: RegistryConfig,
    reconciler: DormantSettingsRebindReconciler | None,
) -> None:
    """Start an explicitly enabled watcher after its initial idle selection.

    ``WATCHER_ENABLE=1`` with no bootstrap path is a supported running-idle
    posture. The first picker selection is committed as ``no_lifecycle``
    because no old root exists to bracket; the long-lived watcher then adopts
    that durable candidate. ``WATCHER_ENABLE=0`` remains disabled.
    """

    if cfg.enable or reconciler is None:
        return
    if not _as_bool(env_str("WATCHER_ENABLE")):
        return
    if (os.getenv("WATCHER_VAULT_PATH") or "").strip():
        return
    record = reconciler.current_record()
    if record.phase != "no_lifecycle" or record.candidate_binding_id is None:
        return
    cfg.vault_path = reconciler.candidate_vault_path(record)
    cfg.enable = True


def _state_path(state_dir: Path, name: str) -> Path:
    safe = "".join([c if c.isalnum() or c in {"-", "_"} else "_" for c in name])
    return state_dir / f"watcher_state_{safe}.json"


def _observation_store_path(checkpoint_path: Path) -> Path:
    return checkpoint_path.with_suffix(".observations.sqlite3")


def _load_registry_state(checkpoint_path: Path) -> WatcherState:
    return WatcherState.load_registry(
        checkpoint_path,
        _observation_store_path(checkpoint_path),
    )


def _build_watchers_payload(
    specs: Iterable[WatcherSpec],
    states: Mapping[str, WatcherState],
) -> dict[str, dict[str, object]]:
    payload: dict[str, dict[str, object]] = {}
    for spec in specs:
        state = states[spec.name]
        payload[spec.name] = {
            "scope_glob": spec.scope_glob,
            "emit_event": spec.emit_event,
            "debounce_ms": spec.debounce_ms,
            "rate_limit_per_min": spec.rate_limit_per_min,
            "ticks_total": state.ticks_run,
            "changed_total": state.changed_detected,
            "emitted_total": state.intents_emitted,
            "errors_total": state.errors,
            "rate_limited_total": state.rate_limited,
            "enqueue_failures_total": state.enqueue_failures_total,
            "scope_status": state.scope_status,
            "observation_status": state.observation_status,
            "scan_in_progress": state.scan_in_progress,
            "scan_generation": state.scan_generation,
        }
        if state.continuation_reason:
            payload[spec.name]["continuation_reason"] = state.continuation_reason
        if state.last_trace_id:
            payload[spec.name]["last_trace_id"] = state.last_trace_id
        if state.last_emitted_event_at is not None:
            payload[spec.name]["last_emitted_event_at"] = state.last_emitted_event_at
    return payload


def _overall_watcher_status(states: Mapping[str, WatcherState]) -> str:
    """Roll per-watcher scope visibility up into the top-level heartbeat status.

    Any watcher that is running blind (zero-match) or misconfigured
    (missing scope-prefix directory) degrades the whole registry heartbeat so
    health surfaces can distinguish "running and seeing files" from "running
    and blind" (#2988).
    """
    if any(state.observation_status == "degraded" for state in states.values()):
        return "degraded"
    if any(state.scan_in_progress for state in states.values()):
        return "catch-up"
    return "healthy-idle"


def _warn_once_per_minute(state: WatcherState, message: str, *, now: float) -> None:
    if state.last_stop_warning is None or now - state.last_stop_warning >= 60:
        print(message)
        state.last_stop_warning = now


def _warn_scope_once_per_interval(
    state: WatcherState,
    message: str,
    *,
    now: float,
    interval: float,
) -> None:
    """Log a scope-visibility warning at most once per `interval` seconds.

    Distinct from `_warn_once_per_minute` (which guards the stop-file warning)
    so scope warnings and stop-file warnings do not clobber each other's
    cooldown windows.
    """
    window = interval if interval and interval > 0 else 60.0
    if state.last_scope_warning is None or now - state.last_scope_warning >= window:
        logger.warning(message)
        state.last_scope_warning = now


def _summary_line(
    name: str,
    state: WatcherState,
    *,
    backoff_active: bool,
    tick_sleep_seconds: float,
) -> str:
    parts = [
        f"name={name}",
        f"ticks={state.ticks_run}",
        f"changed={state.changed_detected}",
        f"emitted={state.intents_emitted}",
        f"errors={state.errors}",
        f"rate_limited={state.rate_limited}",
        f"enqueue_failures={state.enqueue_failures_total}",
        f"backoff={backoff_active}",
        f"tick_sleep={tick_sleep_seconds}",
    ]
    if state.last_trace_id:
        parts.append(f"trace_id={state.last_trace_id}")
    return "watcher summary: " + " ".join(parts)


def _as_bool(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in _TRUE_VALUES


def _as_int(value: str | None, fallback: int) -> int:
    try:
        return int(value) if value is not None else fallback
    except Exception:
        return fallback


def _as_float(value: str | None, *, fallback: float) -> float:
    try:
        return float(value) if value is not None else fallback
    except Exception:
        return fallback


def _parse_int_factory(*, fallback: int):
    return lambda raw: _as_int(raw, fallback=fallback)


def _parse_float_factory(*, fallback: float):
    return lambda raw: _as_float(raw, fallback=fallback)


def _auto_exec_enabled(vault_root: Path) -> bool:
    return resolve_auto_exec_enabled(vault_root=vault_root)


# Vault statuses that mean "no usable vault yet, but not a misconfiguration":
# the registry idles until a vault is opened/initialized instead of fail-exiting
# (#2005 — flips the #1991 hard precondition). A *set-but-missing*
# (status="missing") or otherwise *invalid* vault still fails loud.
_IDLE_VAULT_STATUSES = {"none", "uninitialized"}


def _validate_registry_vault(
    vault_path: Path,
    *,
    read_only: bool = False,
    heal_identity: bool = True,
) -> bool:
    """Return True when the registry should run; False when it should idle.

    Raises only for a *loud* misconfiguration (set-but-missing or invalid vault
    path, or a vault whose settings disable the watcher). An absent or
    uninitialized vault returns False so the caller builds an idle runtime.
    """

    if read_only:
        from app.write_guard import WriteGuard
        # Recovery inspects the canonical configuration but must never perform
        # the normal registry loader's missing-identity heal transition.
        guard = WriteGuard(lambda: {"state": "safe_mode"}, bootstrap_actions=())
        manager = VaultManager(write_guard=guard)
        for name, key in (("vault.md", "vaultId"), ("local.md", "localInstanceId")):
            document = manager.markdown_store.read(vault_path / "settings" / name)
            if not str(document.frontmatter.get(key) or "").strip():
                raise ValueError("watcher registry requires persisted vault identities")
    else:
        manager = VaultManager()
    context = manager.validate_vault(
        vault_path, heal_identity=heal_identity and not read_only
    )
    if context.status in _IDLE_VAULT_STATUSES:
        logger.info(
            "watcher registry idling: no usable vault bound (status=%s path=%s)",
            context.status,
            vault_path,
        )
        return False
    if context.status != "selected":
        detail = f": {context.validation_error}" if context.validation_error else ""
        remedy = (
            f" — run `python -m app.cli vault init --path {vault_path}` to scaffold settings"
            if context.status == "uninitialized"
            else ""
        )
        raise ValueError(
            f"watcher registry requires an initialized selected vault; status={context.status}{detail}{remedy}"
        )
    permissions = manager.permissions_for_context(context)
    if not permissions.enable_vault_watcher:
        raise ValueError("watcher registry is disabled by settings/local.md")
    return True


def db_outbox_required() -> bool:
    """Whether watcher event delivery must reach the DB outbox to count.

    True when ``WATCHER_REQUIRE_DB_OUTBOX`` is set OR when ``STORE_BACKEND=pg``
    — the shipped production default (`config/runtime.defaults.env`), so this
    is NOT an opt-in-only switch. Public because the vault-watcher tick's
    delete-tombstone path must resolve required intent identically (#4214 D3);
    one definition, one answer.
    """
    require_db = resolve_dev_lab_env_value(
        "WATCHER_REQUIRE_DB_OUTBOX",
        default="0",
        logger=logger,
    )
    if _as_bool(require_db):
        return True
    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    return backend == "pg"


# Historical internal name, kept so the in-module call sites below read the same
# as they did before the helper was published.
_db_outbox_required = db_outbox_required


def _has_db_outbox_env() -> bool:
    """Whether the environment names a database the watcher could enqueue into.

    Resolved through the same ``app.config.database`` helper the self-owned
    outbox policy and ``conn_rw()`` use (#4214 D1). Reading only
    ``DATABASE_URL``/``DB_DSN`` here was the same narrow predicate: it made the
    required path raise "DSN required" for a runtime that named its database
    through ``PKM_DB_*``/``POSTGRES_*`` and would have connected fine, and it
    made the optional path skip the DB enqueue for that same runtime.
    """
    return explicit_runtime_database_url(os.environ) is not None


def _panel_candidate_for_path(note_path: Path) -> tuple[bool, bool]:
    try:
        markdown = note_path.read_text(encoding="utf-8")
    except Exception:
        return False, False
    try:
        frontmatter, _ = load_frontmatter(markdown)
    except Exception:
        frontmatter = {}
    if not isinstance(frontmatter, dict):
        frontmatter = {}
    return watcher_panel_candidate_for_path(note_path, frontmatter, markdown), True


def _should_heal_inbox_uuid(cfg: RegistryConfig, rel_path: Path) -> bool:
    inbox_rel = Path(_detect_inbox_dir(cfg.vault_path))
    try:
        rel_path.relative_to(inbox_rel)
        return True
    except Exception:
        return False


def _maybe_heal_ingest_uuid(
    cfg: RegistryConfig,
    state: WatcherState,
    rel_path: Path,
    mtime: float,
    digest: str,
) -> tuple[float, str]:
    if not _should_heal_inbox_uuid(cfg, rel_path):
        return mtime, digest
    note_path = cfg.vault_path / rel_path
    try:
        ensure_note_uuid(note_path, vault_root=cfg.vault_path)
    except Exception as exc:
        state.errors += 1
        print(f"WARN: failed to ensure uuid for {note_path}: {exc}")
        return mtime, digest
    new_mtime = mtime
    try:
        new_mtime = note_path.stat().st_mtime
    except Exception:
        new_mtime = mtime
    hashed = _hash_file(note_path)
    if hashed is None:
        return new_mtime, digest
    new_digest, _ = hashed
    return new_mtime, new_digest


def _emit_panel_events(
    *,
    spec: WatcherSpec,
    cfg: RegistryConfig,
    rel: Path,
    mtime: float,
    digest: str,
    state: WatcherState,
    action_mappings: Mapping[str, PanelActionMapping],
) -> str | None:
    now = time.time()
    last_seen = state.last_seen(str(rel))
    state.update_file_state(str(rel), mtime=mtime, content_hash=digest, seen_at=now)
    if last_seen is not None and (now - last_seen) * 1000 < spec.debounce_ms:
        logger.info(
            "panel emit skipped debounce relative_path=%s debounce_ms=%s",
            str(rel),
            spec.debounce_ms,
        )
        return None
    if state.rate_window_count(now) >= spec.rate_limit_per_min:
        state.rate_limited += 1
        logger.info(
            "panel emit skipped rate_limit relative_path=%s rate_limit_per_min=%s",
            str(rel),
            spec.rate_limit_per_min,
        )
        return None
    emitted_events = _process_panel_note(
        vault_root=cfg.vault_path,
        rel_path=rel,
        outbox_path=cfg.outbox_path,
        state=state,
        action_mappings=action_mappings,
    )
    if emitted_events <= 0:
        logger.info(
            "panel emit produced no events relative_path=%s",
            str(rel),
        )
        return None
    state.intents_emitted += 1
    state.last_emitted_event_at = now
    state.record_rate_event(now)
    state.update_file_state(str(rel), mtime=mtime, content_hash=digest, emitted_at=now)
    trace_id = uuid4().hex
    state.last_trace_id = trace_id
    logger.info(
        "panel emit success relative_path=%s emitted_events=%s trace_id=%s",
        str(rel),
        emitted_events,
        trace_id,
    )
    return trace_id


def _sync_settings_local_state(
    states: Mapping[str, WatcherState],
    *,
    rel_str: str,
    values: Mapping[str, object],
) -> None:
    for state in states.values():
        state.update_file_state(rel_str, settings_runtime_values=values)


def _invalidate_settings_generation(
    states: Mapping[str, WatcherState],
    *,
    rel_str: str,
    values: Mapping[str, object] | None,
) -> None:
    for state in states.values():
        state.invalidate_file_observation(
            rel_str,
            settings_runtime_values=values,
        )


def _record_scan_error(state: WatcherState, count: int = 1) -> None:
    state.errors += count
    state.scan_generation_had_error = True


def _normalized_scan_roots(
    vault_root: Path,
    scan_roots: Iterable[Path],
    *,
    state: WatcherState,
) -> list[Path]:
    """Return deterministic, non-overlapping roots owned by ``vault_root``."""

    try:
        selected_real = vault_root.resolve()
    except OSError:
        _record_scan_error(state)
        return []
    candidates: list[Path] = []
    for root in scan_roots:
        try:
            root_real = root.resolve()
            root_real.relative_to(selected_real)
        except OSError:
            _record_scan_error(state)
            continue
        except ValueError:
            _record_scan_error(state)
            continue
        if root_real != selected_real and (
            (enclosing := nearest_enclosing_vault_root(root_real, search_root=selected_real))
            is None
            or enclosing != selected_real
        ):
            if enclosing is None:
                _record_scan_error(state)
            continue
        if any(root_real == existing or root_real.is_relative_to(existing) for existing in candidates):
            continue
        candidates = [existing for existing in candidates if not existing.is_relative_to(root_real)]
        candidates.append(root_real)
    return sorted(candidates, key=lambda path: path.relative_to(selected_real).as_posix())


def _scan_identity(
    vault_root: Path,
    scan_roots: Iterable[Path],
    scope_glob: str,
    *,
    state: WatcherState | None = None,
) -> str:
    """Identify the concrete vault and roots behind a resumable scan.

    Paths alone are not sufficient: an operator can replace a vault at the same
    pathname while a checkpoint still contains a cursor and observations from
    the old tree. Include filesystem identity and the selected vault marker so
    that such a replacement starts a fresh generation instead of reconciling
    unrelated content.
    """

    identity_had_error = False

    def path_identity(path: Path, *, relative_to: Path | None = None) -> dict[str, object]:
        nonlocal identity_had_error
        try:
            resolved = path.resolve()
            identity = resolved.stat()
            record: dict[str, object] = {
                "path": (
                    resolved.relative_to(relative_to).as_posix()
                    if relative_to is not None
                    else str(resolved)
                ),
                "dev": int(identity.st_dev),
                "ino": int(identity.st_ino),
            }
            return record
        except (OSError, ValueError) as exc:
            identity_had_error = True
            return {
                "path": str(path),
                "error": type(exc).__name__,
            }

    try:
        vault_real = vault_root.resolve()
    except OSError:
        identity_had_error = True
        vault_real = vault_root
    marker = vault_real / "settings" / "vault.md"
    marker_record: dict[str, object]
    try:
        marker_identity = marker.stat()
        marker_record = {
            "dev": int(marker_identity.st_dev),
            "ino": int(marker_identity.st_ino),
            "size": int(marker_identity.st_size),
            "mtime_ns": int(marker_identity.st_mtime_ns),
            "sha256": hashlib.sha256(marker.read_bytes()).hexdigest(),
        }
    except FileNotFoundError:
        marker_record = {"exists": False}
    except OSError as exc:
        identity_had_error = True
        marker_record = {"error": type(exc).__name__}
    roots = [
        path_identity(path, relative_to=vault_real)
        for path in scan_roots
    ]
    encoded = json.dumps(
        {
            "vault": path_identity(vault_real),
            "marker": marker_record,
            "roots": roots,
            "scope": scope_glob,
        },
        sort_keys=True,
    )
    if identity_had_error and state is not None:
        _record_scan_error(state)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _begin_or_resume_scan(
    state: WatcherState,
    *,
    vault_root: Path,
    scan_roots: list[Path],
    scope_glob: str,
    preserve_generation_error: bool = False,
) -> None:
    errors_before_identity = state.errors
    previous_identity = state.scan_identity
    identity = _scan_identity(
        vault_root,
        scan_roots,
        scope_glob,
        state=state,
    )
    identity_had_error = state.errors > errors_before_identity
    if (
        state.scan_in_progress
        and previous_identity == identity
        and not identity_had_error
    ):
        if not 0 <= state.scan_root_index < len(scan_roots):
            _record_scan_error(state)
            state.scan_in_progress = False
            state.scan_stack = []
            state.continuation_reason = "invalid_scan_cursor"
        return
    if (
        previous_identity is not None
        and previous_identity != identity
        and not identity_had_error
        and not preserve_generation_error
    ):
        # A path can be reused for a replacement vault. Relative-path keys in
        # the sidecar are not sufficient authority in that case: retaining
        # them would let the replacement inherit hashes/last-seen state from a
        # different vault and suppress its first observation.
        state.reset_observations_for_new_identity()
    state.scan_generation += 1
    # Keep the last trusted identity while this generation is based on an
    # uncertain root/identity measurement. A synthetic error identity would
    # otherwise look like a verified vault replacement and clear the sidecar
    # either immediately or on the first recovery tick.
    state.scan_identity = (
        previous_identity
        if previous_identity is not None
        and (identity_had_error or preserve_generation_error)
        else identity
    )
    if not identity_had_error and not preserve_generation_error:
        state.observation_identity = state.scan_identity
    state.scan_root_index = 0
    state.scan_stack = []
    state.scan_scope_matched_files = 0
    state.scan_generation_had_error = preserve_generation_error or identity_had_error
    state.scan_in_progress = True
    state.continuation_reason = None


# Entry names, entry paths and the (device, inode) identity of a validated directory.
DirectoryCache = dict[str, tuple[list[str], list[Path], tuple[int, int]]]


def _directory_identity(directory: Path) -> tuple[int, int] | None:
    """(device, inode) of a real directory; ``None`` for a symlink, non-directory or error."""

    try:
        status = directory.lstat()
    except OSError:
        return None
    if not stat_module.S_ISDIR(status.st_mode):
        return None
    return status.st_dev, status.st_ino


def _next_incremental_markdown(
    *,
    vault_root: Path,
    scan_roots: list[Path],
    scope_glob: str,
    state: WatcherState,
    summary: dict[str, object],
    deadline: float,
    directory_cache: DirectoryCache,
    configured_system_dir: Path | str | None = None,
) -> tuple[tuple[Path, float, Path] | None, bool]:
    """Advance the durable DFS cursor and return one eligible markdown file.

    ``bool`` is true only when every configured root drained. Cursor progress is
    recorded before descending/yielding, so a restart resumes after the last
    directory entry rather than replaying the root prefix.

    A directory is validated (companion, containment, nested-vault boundary) when
    it enters ``directory_cache``. Later entries of the same directory recheck only
    its identity, so an idle scan does not re-resolve the path chain per file
    (#6811). A replaced directory has another identity and is validated again.
    """

    try:
        selected_real = vault_root.resolve()
    except OSError:
        _record_scan_error(state)
        state.scan_in_progress = False
        state.scan_stack = []
        return None, True
    system_dir = (
        configured_system_dir
        if configured_system_dir is not None
        else resolve_vault_system_dir_rel_or_default(selected_real)
    )
    while state.scan_root_index < len(scan_roots):
        if time.monotonic() >= deadline:
            return None, False
        root = scan_roots[state.scan_root_index]
        if not state.scan_stack:
            try:
                root_rel = root.relative_to(selected_real).as_posix()
            except ValueError:
                state.scan_root_index += 1
                continue
            state.scan_stack = [{"dir": root_rel, "after": ""}]

        frame = state.scan_stack[-1]
        directory = selected_real / frame["dir"]
        cached = directory_cache.get(frame["dir"])
        if cached is not None and _directory_identity(directory) != cached[2]:
            directory_cache.pop(frame["dir"], None)
            cached = None
        if cached is None:
            # A retained pre-fix DFS checkpoint may resume inside companions.
            # Advance that cursor without publishing its shared source UUID.
            if is_companion_path(directory, selected_real, configured_system_dir=system_dir):
                state.scan_stack.pop()
                if not state.scan_stack:
                    state.scan_root_index += 1
                continue
            try:
                resolved_directory = directory.resolve()
                resolved_directory.relative_to(selected_real)
            except (OSError, ValueError):
                _record_scan_error(state)
                state.scan_stack.pop()
                continue
            identity = _directory_identity(directory)
            if identity is None:
                _record_scan_error(state)
                state.scan_stack.pop()
                continue
            # The selected root is itself expected to carry this marker. Only a
            # marker strictly below it is a nested-vault boundary; treating the
            # root marker as nested would recreate the root frame forever in every
            # production vault.
            if resolved_directory != selected_real:
                enclosing = nearest_enclosing_vault_root(
                    resolved_directory, search_root=selected_real
                )
                if enclosing is None:
                    _record_scan_error(state)
                    state.scan_stack.pop()
                    continue
                if enclosing != selected_real:
                    state.scan_stack.pop()
                    continue
            try:
                entries = sorted(directory.iterdir(), key=lambda path: path.name)
            except OSError:
                _record_scan_error(state)
                state.scan_stack.pop()
                continue
            cached = ([entry.name for entry in entries], entries, identity)
            directory_cache[frame["dir"]] = cached
        names, entries, _identity = cached
        candidate_index = bisect_right(names, frame.get("after", ""))
        if candidate_index >= len(entries):
            state.scan_stack.pop()
            if not state.scan_stack:
                state.scan_root_index += 1
            continue
        candidate = entries[candidate_index]

        frame["after"] = candidate.name
        summary["scan_progress_entries"] = int(summary.get("scan_progress_entries", 0)) + 1
        if candidate.name.startswith("."):
            continue
        try:
            candidate_lstat = candidate.lstat()
            candidate_is_symlink = stat_module.S_ISLNK(candidate_lstat.st_mode)
            candidate_stat = candidate.stat() if candidate_is_symlink else candidate_lstat
        except OSError:
            _record_scan_error(state)
            continue
        candidate_is_dir = stat_module.S_ISDIR(candidate_stat.st_mode)
        candidate_is_file = stat_module.S_ISREG(candidate_stat.st_mode)
        if candidate_is_dir:
            if candidate_is_symlink:
                continue
            if candidate.name == "companions" and is_companion_path(
                candidate, selected_real, configured_system_dir=system_dir
            ):
                continue
            marker = candidate.joinpath("settings", "vault.md")
            try:
                marker_is_file = stat_module.S_ISREG(marker.stat().st_mode)
            except FileNotFoundError:
                marker_is_file = False
            except OSError:
                _record_scan_error(state)
                continue
            if marker_is_file:
                continue
            try:
                child_rel = candidate.relative_to(selected_real).as_posix()
            except ValueError:
                continue
            state.scan_stack.append({"dir": child_rel, "after": ""})
            continue
        if not candidate.name.endswith(".md") or not candidate_is_file:
            continue
        if is_conflict_artifact(candidate.name):
            continue
        # A regular file belongs to its validated directory, which is neither a
        # companion directory nor outside the vault. Only a symlink can lead there.
        if candidate_is_symlink and is_companion_path(
            candidate, selected_real, configured_system_dir=system_dir
        ):
            continue
        try:
            rel = candidate.relative_to(selected_real)
            if candidate_is_symlink:
                real = candidate.resolve()
                real.relative_to(selected_real)
                if nearest_enclosing_vault_root(real, search_root=selected_real) != selected_real:
                    continue
            mtime = candidate_stat.st_mtime
        except (OSError, ValueError):
            _record_scan_error(state)
            continue
        if not _matches_scope(rel, scope_glob) and not is_settings_source_path(rel):
            continue
        return (rel, mtime, candidate), False

    state.scan_in_progress = False
    state.scan_stack = []
    return None, True


def source_backed_registry_inventory(cfg: RegistryConfig) -> frozenset[Path]:
    """Drain the real scanner privately with memory-only state and no effects.

    Recovery must not infer exclusion from a parallel approximation of nested
    vaults, settings roots, hidden paths, companions, conflicts or scope rules.
    No observation sidecar, event, source heal, checkpoint or tick is opened.
    """
    paths: set[Path] = set()
    root = cfg.vault_path.resolve(strict=True)
    for spec in cfg.specs:
        if spec.emit_event != INGEST_VAULT_CHANGED:
            continue
        state = WatcherState()
        roots = _normalized_scan_roots(root, registry_scan_roots(root, spec.scope_glob), state=state)
        _begin_or_resume_scan(state, vault_root=root, scan_roots=roots, scope_glob=spec.scope_glob)
        cache: DirectoryCache = {}
        while True:
            entry, complete = _next_incremental_markdown(
                vault_root=root, scan_roots=roots, scope_glob=spec.scope_glob,
                state=state, summary={}, deadline=float("inf"), directory_cache=cache,
            )
            if entry is not None:
                paths.add(entry[2])
            if complete:
                break
        if state.errors or state.scan_generation_had_error:
            raise ValueError("producer inventory ambiguous")
    return frozenset(paths)


def source_backed_registry_observations(
    cfg: RegistryConfig,
) -> tuple[RegistryIngestObservation, ...]:
    """Read the exact ordinary ingest inventory as stable private observations.

    The supervised source-persistence operation uses this read-only adapter to
    invoke the existing worker handler without opening watcher state or an
    unrelated durable outbox queue.  A path claimed by more than one ingest
    specification is ambiguous and therefore refused instead of being run
    twice.
    """
    root = cfg.vault_path.resolve(strict=True)
    observations: dict[Path, RegistryIngestObservation] = {}
    system_dir = resolve_vault_system_dir_rel_or_default(root)
    for spec in cfg.specs:
        if spec.emit_event != INGEST_VAULT_CHANGED:
            continue
        state = WatcherState()
        roots = _normalized_scan_roots(
            root, registry_scan_roots(root, spec.scope_glob), state=state,
        )
        _begin_or_resume_scan(
            state, vault_root=root, scan_roots=roots, scope_glob=spec.scope_glob,
        )
        cache: DirectoryCache = {}
        while True:
            entry, complete = _next_incremental_markdown(
                vault_root=root,
                scan_roots=roots,
                scope_glob=spec.scope_glob,
                state=state,
                summary={},
                deadline=float("inf"),
                directory_cache=cache,
            )
            if entry is not None:
                relative, mtime, path = entry
                if not is_settings_control_path(
                    relative, configured_system_dir=system_dir,
                ):
                    hashed = _hash_file(path)
                    if hashed is None:
                        raise ValueError("producer inventory ambiguous")
                    digest, _size = hashed
                    if path in observations:
                        raise ValueError("producer inventory ambiguous")
                    observations[path] = RegistryIngestObservation(
                        path, relative, mtime, digest, spec.name,
                    )
            if complete:
                break
        if state.errors or state.scan_generation_had_error:
            raise ValueError("producer inventory ambiguous")
    return tuple(
        observations[path]
        for path in sorted(observations, key=lambda item: item.relative_to(root).as_posix())
    )


def _capture_settings_source_snapshot(
    *,
    vault_root: Path,
    scan_roots: Iterable[Path],
    state: WatcherState,
) -> dict[str, tuple[float, str] | None]:
    """Capture every physical settings source before a shared bundle reload."""

    snapshot: dict[str, tuple[float, str] | None] = {}
    source_root_names = {SETTINGS_SOURCE_DIR_NAME, LEGACY_COMPILED_DIR.name}
    for scan_root in scan_roots:
        try:
            root_rel = scan_root.relative_to(vault_root)
        except ValueError:
            continue
        if len(root_rel.parts) != 1 or root_rel.parts[0] not in source_root_names:
            continue
        if not scan_root.exists():
            continue
        for path in sorted(scan_root.rglob("*.md"), key=str):
            try:
                rel = path.relative_to(vault_root)
                if not is_settings_source_path(rel):
                    continue
                mtime = path.stat().st_mtime
                hashed = _hash_file(path)
            except (OSError, ValueError):
                continue
            if hashed is not None:
                snapshot[str(rel)] = (mtime, hashed[0])

    # A source already known to the watcher may be absent at snapshot time. Keep
    # that absence distinguishable from a path that could not be snapshotted so
    # a deletion observed after reload start remains retryable.
    for rel_str in state.file_paths():
        rel = Path(rel_str)
        if is_settings_source_path(rel):
            snapshot.setdefault(rel_str, None)
    return snapshot


def _collect_changed_entries(
    cfg: RegistryConfig,
    spec: WatcherSpec,
    state: WatcherState,
    summary: dict[str, object],
    *,
    scan_roots: Iterable[Path],
    states: Mapping[str, WatcherState],
    handled_settings_sources: set[Path] | None = None,
    settings_source_reload_results: dict[str, object] | None = None,
    observation_only: bool = False,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
) -> tuple[list[ChangedEntry], list[str]]:
    changed_entries: list[ChangedEntry] = []
    scanned_paths: list[str] = []
    errors_before_root_normalization = state.errors
    settings_source_reload_results = (
        settings_source_reload_results
        if settings_source_reload_results is not None
        else {}
    )
    roots = _normalized_scan_roots(cfg.vault_path, scan_roots, state=state)
    preflight_generation_error = state.errors > errors_before_root_normalization
    _begin_or_resume_scan(
        state,
        vault_root=cfg.vault_path,
        scan_roots=roots,
        scope_glob=spec.scope_glob,
        preserve_generation_error=preflight_generation_error,
    )
    deadline = time.monotonic() + (cfg.max_elapsed_ms_per_tick / 1000.0)
    directory_cache: DirectoryCache = {}
    # Bound configuration to this vault/tick, including resumed generations.
    # Refresh after a successful source reload; never cache it process-wide.
    system_dir = resolve_vault_system_dir_rel_or_default(cfg.vault_path)
    while int(summary["scanned_files"]) < cfg.max_scanned_files_per_tick:
        if int(summary["bytes_read"]) >= cfg.max_bytes_read_per_tick:
            state.continuation_reason = "byte_budget"
            break
        if time.monotonic() >= deadline:
            state.continuation_reason = "elapsed_budget"
            break
        next_file, exhausted = _next_incremental_markdown(
            vault_root=cfg.vault_path,
            scan_roots=roots,
            scope_glob=spec.scope_glob,
            state=state,
            summary=summary,
            deadline=deadline,
            directory_cache=directory_cache,
            configured_system_dir=system_dir,
        )
        if next_file is None:
            if not exhausted:
                state.continuation_reason = "elapsed_budget"
            break
        rel, mtime, path = next_file
        summary["scanned_files"] = int(summary["scanned_files"]) + 1
        # Settings sources are scanned outside a narrow content scope so their
        # runtime configuration can reload.  They must not, however, make a
        # blind content scope look healthy.
        if _matches_scope(rel, spec.scope_glob):
            summary["scope_matched_files"] = int(summary.get("scope_matched_files", 0)) + 1
            state.scan_scope_matched_files += 1
        rel_str = str(rel)
        scanned_paths.append(rel_str)
        previous_file_state = state.file_entry(rel_str) or {}
        is_priority = not observation_only and state.throttle_priority == rel_str
        if is_priority:
            state.throttle_priority_generation = state.scan_generation
        last_mtime_value = previous_file_state.get("mtime")
        last_mtime = float(last_mtime_value) if last_mtime_value is not None else None
        previous_hash_value = previous_file_state.get("hash")
        previous_hash = str(previous_hash_value) if previous_hash_value is not None else None
        if (
            last_mtime is not None
            and last_mtime == mtime
            and not is_runtime_gating_owner_path(rel)
        ):
            if is_priority:
                state.clear_throttle_priority()
            if observation_only:
                state.mark_scan_generation_seen(rel_str)
            else:
                state.update_file_state(rel_str, mtime=mtime, content_hash=previous_hash)
            continue
        hashed = _hash_file(path)
        if hashed is None:
            # Preserve presence for an existing observation without creating
            # an empty observation for a file that has never been accepted.
            _record_scan_error(state)
            if is_priority:
                state.clear_throttle_priority()
            if state.file_entry(rel_str) is not None:
                state.mark_scan_generation_seen(rel_str)
            _mark_scan_incomplete(summary, reason="hash")
            continue
        digest, read_bytes = hashed
        summary["hashed_files"] = int(summary["hashed_files"]) + 1
        summary["bytes_read"] = int(summary["bytes_read"]) + read_bytes
        if previous_hash is not None and previous_hash == digest:
            if is_priority:
                state.clear_throttle_priority()
            if observation_only:
                state.mark_scan_generation_seen(rel_str)
            else:
                state.update_file_state(rel_str, mtime=mtime, content_hash=digest)
            continue
        if observation_only:
            # Recovery establishes only filesystem presence.  In particular,
            # do not route settings deltas or source events here: their
            # accepted state and delivery cursor must remain available to the
            # first stable ordinary tick.
            state.mark_scan_generation_seen(rel_str)
            if not is_settings_source_path(rel) and not is_settings_control_path(
                rel,
                configured_system_dir=system_dir,
            ):
                changed_entries.append(ChangedEntry(rel_path=rel, mtime=mtime, digest=digest))
            continue
        settings_delta = handle_settings_detected_delta(
            vault_root=cfg.vault_path,
            rel_path=rel,
            previous_values=(
                dict(previous_file_state["settings_runtime_values"])
                if isinstance(previous_file_state.get("settings_runtime_values"), dict)
                else None
            ),
            observed_digest=digest,
            observed_missing=False,
            legacy_screen_retention_reader=legacy_screen_retention_reader,
            screen_control_grant_revoker=screen_control_grant_revoker,
        )
        if settings_delta.errors:
            _record_scan_error(state, len(settings_delta.errors))
            summary["settings_write_errors_in_tick"] = int(summary.get("settings_write_errors_in_tick", 0)) + len(
                settings_delta.errors
            )
        if settings_delta.receipts:
            summary["settings_receipts_in_tick"] = int(summary.get("settings_receipts_in_tick", 0)) + len(
                settings_delta.receipts
            )
        if settings_delta.processed_digest is not None:
            digest = settings_delta.processed_digest
        if settings_delta.deferred:
            # The gating delta could not be routed (vault not selected). Do
            # not record the file as seen: it must re-process on a later tick
            # once the vault validates, or the unrouted on-disk edit would
            # silently become effective through resolution.
            _invalidate_settings_generation(
                states,
                rel_str=rel_str,
                values=settings_delta_state_values(settings_delta),
            )
            continue
        if is_settings_source_path(rel):
            # Settings markdown is runtime control input, never ordinary vault
            # content. Every source path maps to one full effective bundle, so
            # a tick attempts that reload at most once even when canonical and
            # legacy roots both contain source markdown. On success each
            # physical path is observed; on failure none are advanced, keeping
            # every source retryable on the next scan generation.
            if "full_bundle" in settings_source_reload_results:
                source_snapshot = settings_source_reload_results.get(
                    "full_bundle_snapshot"
                )
                expected_observation = (
                    source_snapshot.get(rel_str)
                    if isinstance(source_snapshot, dict)
                    else None
                )
                if (
                    settings_source_reload_results["full_bundle"] is True
                    and isinstance(expected_observation, tuple)
                    and expected_observation == (mtime, digest)
                ):
                    state.update_file_state(rel_str, mtime=mtime, content_hash=digest)
                continue
            settings_source_reload_results["full_bundle_snapshot"] = (
                _capture_settings_source_snapshot(
                    vault_root=cfg.vault_path,
                    scan_roots=roots,
                    state=state,
                )
            )
            source_delta = handle_settings_source_delta(
                rel_path=rel,
                vault_root=cfg.vault_path,
            )
            source_reload_succeeded = source_delta.reloaded and not source_delta.errors
            settings_source_reload_results["full_bundle"] = source_reload_succeeded
            if source_reload_succeeded:
                system_dir = resolve_vault_system_dir_rel_or_default(cfg.vault_path)
                summary["settings_source_reloads_in_tick"] = (
                    int(summary.get("settings_source_reloads_in_tick", 0)) + 1
                )
                state.update_file_state(rel_str, mtime=mtime, content_hash=digest)
                if handled_settings_sources is not None:
                    handled_settings_sources.add(rel)
            if source_delta.errors:
                _record_scan_error(state, len(source_delta.errors))
                summary["settings_source_errors_in_tick"] = int(
                    summary.get("settings_source_errors_in_tick", 0)
                ) + len(source_delta.errors)
            elif not source_reload_succeeded:
                _record_scan_error(state)
                summary["settings_source_errors_in_tick"] = int(
                    summary.get("settings_source_errors_in_tick", 0)
                ) + 1
            continue
        if is_settings_control_path(
            rel,
            configured_system_dir=system_dir,
        ):
            state.update_file_state(rel_str, mtime=mtime, content_hash=digest)
            if settings_delta.values is not None:
                _sync_settings_local_state(
                    states,
                    rel_str=rel_str,
                    values=settings_delta_state_values(settings_delta) or {},
                )
            changed_entries.append(
                ChangedEntry(rel_path=rel, mtime=mtime, digest=digest)
            )
            continue
        changed_entries.append(ChangedEntry(rel_path=rel, mtime=mtime, digest=digest))
        if settings_delta.values is not None:
            _sync_settings_local_state(
                states,
                rel_str=rel_str,
                values=settings_delta_state_values(settings_delta) or {},
            )
        if int(summary["bytes_read"]) >= cfg.max_bytes_read_per_tick:
            state.continuation_reason = "byte_budget"
            break
        if time.monotonic() >= deadline:
            state.continuation_reason = "elapsed_budget"
            break
    if state.scan_in_progress and state.continuation_reason is None:
        state.continuation_reason = "file_budget"
    if not state.scan_in_progress:
        state.continuation_reason = None
    summary["scan_in_progress"] = state.scan_in_progress
    summary["scan_generation"] = state.scan_generation
    summary["scan_generation_had_error"] = state.scan_generation_had_error
    summary["scan_progress_entries"] = int(summary.get("scan_progress_entries", 0))
    summary["continuation_reason"] = state.continuation_reason
    return changed_entries, scanned_paths


def _should_skip_changed_entry(
    *,
    spec: WatcherSpec,
    state: WatcherState,
    last_seen: float | None,
    now: float,
) -> tuple[bool, str | None]:
    if last_seen is not None and (now - last_seen) * 1000 < spec.debounce_ms:
        return True, "debounce"
    if state.rate_window_count(now) >= spec.rate_limit_per_min:
        state.rate_limited += 1
        return True, "rate_limit"
    return False, None


def _panel_emit_allowed(
    *,
    cfg: RegistryConfig,
    rel_path: Path,
    summary: dict[str, object],
    panel_auto_exec_enabled: bool,
    state: WatcherState,
) -> bool:
    if not watcher_panel_writeback_allowed(rel_path, vault_root=cfg.vault_path):
        summary["panel_skipped_policy"] = int(summary.get("panel_skipped_policy", 0)) + 1
        return False
    candidate, ok = _panel_candidate_for_path(cfg.vault_path / rel_path)
    if not ok:
        state.errors += 1
        return False
    if candidate:
        summary["panel_candidates"] = int(summary.get("panel_candidates", 0)) + 1
    else:
        summary["panel_skipped_policy"] = int(summary.get("panel_skipped_policy", 0)) + 1
        return False
    if not panel_auto_exec_enabled:
        summary["panel_skipped_auto_exec"] = int(summary.get("panel_skipped_auto_exec", 0)) + 1
        return False
    return True


def _emit_changed_entry(
    *,
    cfg: RegistryConfig,
    spec: WatcherSpec,
    state: WatcherState,
    summary: dict[str, object],
    entry: ChangedEntry,
    now: float,
    panel_auto_exec_enabled: bool,
    action_mappings: Mapping[str, PanelActionMapping],
    process_panel_notes_inline: bool,
    allow_source_writeback: bool = True,
    ingest_changed_payload: Callable[..., dict[str, object]] | None = None,
) -> str | None:
    if spec.emit_event == INGEST_VAULT_CHANGED and ingest_changed_payload is None:
        raise RuntimeError("Watcher ingest payload interpretation is required before delivery.")
    rel_path = str(entry.rel_path)
    previous_file_state = state.file_entry(rel_path)
    previous = previous_file_state or {}
    activity = [float(previous[key]) for key in ("last_seen", "last_emitted") if previous.get(key) is not None]
    # Older checkpoints may carry last_emitted without last_seen. Both are
    # relevant to the existing debounce interval, and neither advances when a
    # changed observation is temporarily deferred.
    last_seen = max(activity) if activity else None
    required_db = (
        spec.emit_event in {PANEL_SCAN_REQUESTED, INGEST_VAULT_CHANGED}
        and _db_outbox_required()
    )
    if is_settings_control_path(
        entry.rel_path,
        configured_system_dir=resolve_vault_system_dir_rel_or_default(
            cfg.vault_path
        ),
    ):
        state.update_file_state(rel_path, mtime=entry.mtime, content_hash=entry.digest, seen_at=now)
        return None
    if state.throttle_priority is not None and state.throttle_priority != rel_path:
        # Keep scanning settings and the rest of the vault while reserving
        # the next available slot for the oldest rate-deferred observation.
        if previous_file_state is not None:
            state.mark_scan_generation_seen(rel_path)
        if state.rate_window_count(now) >= spec.rate_limit_per_min:
            state.rate_limited += 1
            summary["rate_limited_in_tick"] = int(summary.get("rate_limited_in_tick", 0)) + 1
        return None
    should_skip, reason = _should_skip_changed_entry(spec=spec, state=state, last_seen=last_seen, now=now)
    if should_skip:
        # Preserve the last accepted cursor so a later scan sees this change
        # again. Mark an existing sidecar row present for this scan generation
        # without creating a row for a file never delivered at all.
        if previous_file_state is not None:
            state.mark_scan_generation_seen(rel_path)
        if reason == "rate_limit":
            if state.throttle_priority is None:
                state.throttle_priority = rel_path
            if state.throttle_priority == rel_path:
                state.throttle_priority_generation = state.scan_generation
            summary["rate_limited_in_tick"] = int(summary.get("rate_limited_in_tick", 0)) + 1
        return None
    if spec.emit_event == "panel.scan.requested" and not _panel_emit_allowed(
        cfg=cfg,
        rel_path=entry.rel_path,
        summary=summary,
        panel_auto_exec_enabled=panel_auto_exec_enabled,
        state=state,
    ):
        state.update_file_state(rel_path, mtime=entry.mtime, content_hash=entry.digest, seen_at=now)
        if state.throttle_priority == rel_path:
            state.clear_throttle_priority()
        return None
    current_mtime = entry.mtime
    current_digest = entry.digest
    if spec.emit_event == INGEST_VAULT_CHANGED and allow_source_writeback:
        current_mtime, current_digest = _maybe_heal_ingest_uuid(
            cfg, state, entry.rel_path, current_mtime, current_digest
        )
    try:
        trace_id = _emit_watch_event(
            spec=spec,
            cfg=cfg,
            outbox_path=cfg.outbox_path,
            vault_root=cfg.vault_path,
            rel_path=entry.rel_path,
            mtime=current_mtime,
            content_hash=current_digest,
            state=state,
            required_db=required_db,
            ingest_changed_payload=ingest_changed_payload,
        )
    except Exception:
        # Delivery and its durable observation cursor are one state
        # transition: if emission fails, restore the pre-observation state so
        # finalization cannot suppress an unchanged-file retry.
        #
        # Not gated on required_db (#4214 D6): the non-required path can raise
        # too — `append_jsonl_outbox_event` is unwrapped, so an OSError on the
        # compensating JSONL sink propagates here with NEITHER sink written.
        # Rolling back only for required delivery dropped that observation
        # permanently once `_finalize_spec_tick` saved the advanced cursor.
        state.restore_file_state(rel_path, previous_file_state)
        raise
    if not trace_id:
        state.update_file_state(rel_path, mtime=current_mtime, content_hash=current_digest, seen_at=now)
        if state.throttle_priority == rel_path:
            state.clear_throttle_priority()
        return None
    state.last_trace_id = trace_id
    state.intents_emitted += 1
    state.last_emitted_event_at = now
    state.record_rate_event(now)
    state.update_file_state(
        str(entry.rel_path),
        mtime=current_mtime,
        content_hash=current_digest,
        seen_at=now,
        emitted_at=now,
        trace_id=trace_id,
    )
    if state.throttle_priority == rel_path:
        state.clear_throttle_priority()
    if (
        spec.emit_event == PANEL_SCAN_REQUESTED
        and process_panel_notes_inline
        and allow_source_writeback
    ):
        _process_panel_note(
            vault_root=cfg.vault_path,
            rel_path=entry.rel_path,
            outbox_path=cfg.outbox_path,
            state=state,
            action_mappings=action_mappings,
        )
    return trace_id


def _emit_watch_event(
    *,
    spec: WatcherSpec,
    cfg: RegistryConfig,
    outbox_path: Path,
    vault_root: Path,
    rel_path: Path,
    mtime: float,
    content_hash: str | None,
    state: WatcherState,
    required_db: bool | None = None,
    ingest_changed_payload: Callable[..., dict[str, object]] | None = None,
) -> str | None:
    if spec.emit_event == "panel.scan.requested":
        trace_id = uuid4().hex
        payload = {
            "vault_path": str(vault_root / rel_path),
            "relative_path": str(rel_path),
            "mtime": mtime,
            "hash": content_hash,
            "watcher": spec.name,
        }
        event = OutboxEvent(
            event=PANEL_SCAN_REQUESTED,
            source="watcher.registry",
            trace_id=trace_id,
            payload=payload,
        )
        require_db = _db_outbox_required() if required_db is None else required_db
        if require_db and not _has_db_outbox_env():
            raise RuntimeError(
                "Required watcher DB outbox delivery, but the runtime names no database: "
                "set DATABASE_URL/DB_DSN (or the PKM_DB_*/POSTGRES_* keys "
                "resolve_runtime_database_url reads)."
            )
        if require_db or _has_db_outbox_env():
            try:
                # Required delivery reaches the durable DB sink first. A DB
                # failure must not leave a JSONL event that the retry would
                # append again with a new trace id.
                write_outbox_event(
                    event,
                    idempotency_key=derive_idempotency_key(
                        PANEL_SCAN_REQUESTED, str(rel_path), payload_fingerprint(payload)
                    ),
                    required_db=require_db,
                    producer="watcher.registry.panel_scan_requested",
                )
            except Exception:
                state.enqueue_failures_total += 1
                if require_db:
                    raise
                logger.exception(
                    "watcher db outbox enqueue failed topic=%s trace_id=%s note_path=%s relative_path=%s",
                    PANEL_SCAN_REQUESTED,
                    trace_id,
                    str(vault_root / rel_path),
                    str(rel_path),
                )
        append_jsonl_outbox_event(outbox_path, event, default_source="watcher.registry")
        return trace_id

    trace_id = uuid4().hex
    if spec.emit_event == INGEST_VAULT_CHANGED and ingest_changed_payload is None:
        raise RuntimeError("Watcher ingest payload interpretation is required before delivery.")
    payload = (ingest_changed_payload or _vault_changed_payload_fields)(
        vault_root=vault_root,
        relative_path=rel_path,
        mtime=mtime,
        content_hash=content_hash,
        watcher=spec.name,
    )
    event = {
        "event": spec.emit_event,
        "event_id": uuid4().hex,
        "trace_id": trace_id,
        "timestamp": _now_iso(),
        "source": "watcher.registry",
        "payload": payload,
    }
    if spec.emit_event == INGEST_VAULT_CHANGED:
        require_db = _db_outbox_required() if required_db is None else required_db
        if require_db and not _has_db_outbox_env():
            raise RuntimeError(
                "Required watcher DB outbox delivery, but the runtime names no database: "
                "set DATABASE_URL/DB_DSN (or the PKM_DB_*/POSTGRES_* keys "
                "resolve_runtime_database_url reads)."
            )
        if require_db or _has_db_outbox_env():
            try:
                # Required delivery reaches the durable DB sink first. A DB
                # failure must not leave a JSONL event that the retry would
                # append again with a new event id/trace id.
                insert_object_and_outbox(
                    payload,
                    spec.emit_event,
                    trace_id=trace_id,
                    source="watcher.registry",
                    required_db=require_db,
                    producer="watcher.registry.watch_event",
                )
            except Exception:
                state.enqueue_failures_total += 1
                if require_db:
                    raise
                logger.exception(
                    "watcher db outbox enqueue failed topic=%s trace_id=%s note_path=%s relative_path=%s",
                    spec.emit_event,
                    trace_id,
                    str(vault_root / rel_path),
                    str(rel_path),
                )
        append_jsonl_outbox_event(outbox_path, event, default_source="watcher.registry")
        return trace_id
    append_jsonl_outbox_event(outbox_path, event, default_source="watcher.registry")
    return trace_id



def _enter_background_lifecycle_fence(
    cfg: RegistryConfig,
    rebind_cycle: object | None,
    cycle_fence: ExitStack,
) -> None:
    """MVR-06B: run an ordinary cycle under the shared per-binding effect lease.

    After the bridge handoff every ordinary watcher batch holds this process's
    supervisor effect (ownership fence -> shared lease -> revalidated registry/auth/GOV)
    through its I/O and receipts, on the durable binding's root rather than the boot env
    root. The bracketing ``prepared``/``committed``/``recovery`` scans stay the
    journal-bound reconciler, which removal keeps admitted while it seals ordinary
    holders. A failed, sealed, stale, or empty lifecycle performs no vault effect this
    cycle; the next cycle reconciles again. Before the handoff this is a no-op.
    """

    from app.instance.background_supervisor import (
        BackgroundBindingIdle,
        BackgroundLifecycleError,
        process_background_supervisor,
    )
    from app.instance.binding_effect_lease import BindingEffectLeaseError

    from app.instance.scalar_binding_runtime import (
        background_effect_runtime,
        frozen_binding_effect,
        reconciler_old_root_runtime,
    )

    mode = getattr(rebind_cycle, "mode", None)
    if mode in {"prepared", "committed", "recovery"}:
        record = getattr(rebind_cycle, "record", None)
        prior = None if record is None else record.prior_binding_id
        supervisor = process_background_supervisor("watcher") if prior is not None else None
        if supervisor is not None and prior is not None:
            # Stamp the bracketing scan under the binding it brackets: the boot env root
            # may be another binding, and a removal's prior is no longer registered.
            cycle_fence.enter_context(
                frozen_binding_effect(
                    reconciler_old_root_runtime(
                        supervisor, binding_id=prior, root=Path(cfg.vault_path)
                    )
                )
            )
        return
    try:
        supervisor = process_background_supervisor("watcher")
        if supervisor is None:
            return
        # MVR-06D: a many-binding cycle names its own binding; its effect leases only it.
        lifecycle = cycle_fence.enter_context(supervisor.effect(_MANY_BINDING_TARGET.get()))
        # Every emission of this cycle resolves this generation, never the boot env root.
        cycle_fence.enter_context(
            frozen_binding_effect(background_effect_runtime(supervisor, lifecycle))
        )
    except (BackgroundLifecycleError, BackgroundBindingIdle, BindingEffectLeaseError, RegistryError) as exc:
        if cfg.enable:
            logger.warning("watcher cycle holds no vault effect: %s", exc)
        cycle_fence.callback(setattr, cfg, "enable", cfg.enable)
        cfg.enable = False
        return
    cfg.vault_path = Path(lifecycle.root)
    if not cfg.enable and _as_bool(env_str("WATCHER_ENABLE")):
        # A requested watcher that went idle adopts the durable binding, e.g. explicit-empty
        # followed by a governed add. ``WATCHER_ENABLE=0`` stays disabled.
        cfg.enable = True


def _run_spec_tick(
    cfg: RegistryConfig,
    spec: WatcherSpec,
    state: WatcherState,
    *,
    now: float,
    states: Mapping[str, WatcherState] | None = None,
    process_panel_notes_inline: bool = False,
    allow_source_writeback: bool = True,
    handled_settings_sources: set[Path] | None = None,
    settings_source_reload_results: dict[str, object] | None = None,
    retain_unemitted_observations: int | None = None,
    observation_only: bool = False,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
    ingest_changed_payload: Callable[..., dict[str, object]] | None = None,
) -> dict[str, object]:
    tick_start = now
    handled_settings_sources = handled_settings_sources if handled_settings_sources is not None else set()
    settings_source_reload_results = (
        settings_source_reload_results
        if settings_source_reload_results is not None
        else {}
    )
    state.ticks_run += 1
    errors_before = state.errors

    summary: dict[str, object] = {
        "changed_in_tick": 0,
        "emitted_in_tick": 0,
        "rate_limited_in_tick": 0,
        "backoff_active": False,
        "kill_switch": False,
        "ticks_run": state.ticks_run,
        "intents_emitted": state.intents_emitted,
        "changed_detected": state.changed_detected,
        "errors": state.errors,
        "errors_in_tick": 0,
        "rate_limited": state.rate_limited,
        "enqueue_failures_total": state.enqueue_failures_total,
        "scanned_files": 0,
        "scope_matched_files": 0,
        "hashed_files": 0,
        "bytes_read": 0,
        "scope_glob": spec.scope_glob,
        "panel_candidates": 0,
        "panel_skipped_policy": 0,
        "panel_skipped_auto_exec": 0,
        "rebind_observations": [],
        "rebind_unemitted_observations": 0,
        "scan_complete": True,
        "scan_errors_in_tick": 0,
    }

    if not cfg.enable:
        summary["disabled"] = True
        state.observation_status = "degraded"
        summary["observation_status"] = state.observation_status
        return _finalize_spec_tick(cfg, state, summary, tick_start, None, spec.name)

    if cfg.stop_file.exists():
        summary["kill_switch"] = True
        _warn_once_per_minute(state, f"WATCHER_STOP present at {cfg.stop_file}; pausing.", now=now)
        return _finalize_spec_tick(cfg, state, summary, tick_start, None, spec.name)

    if state.in_backoff(now):
        summary["backoff_active"] = True
        return _finalize_spec_tick(cfg, state, summary, tick_start, None, spec.name)

    if not cfg.vault_path.exists() or not cfg.vault_path.is_dir():
        state.errors += 1
        state.save(_state_path(cfg.state_dir, spec.name))
        raise FileNotFoundError(f"Vault path not found: {cfg.vault_path}")

    try:
        scan_roots = registry_scan_roots(cfg.vault_path, spec.scope_glob)
    except FileNotFoundError as exc:
        # Static scope-prefix directory does not exist under the bound vault
        # (e.g. an env scope glob naming a folder the vault does not have).
        # Fail loud (a warning naming the directory) rather than crashing the
        # tick loop or silently reporting a clean "healthy" tick (#2988).
        state.scope_status = "missing_prefix"
        summary["scope_status"] = "missing_prefix"
        summary["scope_missing_detail"] = str(exc)
        summary["scope_glob"] = spec.scope_glob
        _warn_scope_once_per_interval(
            state,
            f"WATCHER_SCOPE_MISSING_PREFIX: watcher={spec.name} scope_glob={spec.scope_glob!r} {exc}",
            now=now,
            interval=cfg.summary_interval,
        )
        return _finalize_spec_tick(cfg, state, summary, tick_start, None, spec.name)

    active_states = states or {spec.name: state}
    observation_checkpoints = {
        name: active_state.checkpoint_observations()
        for name, active_state in active_states.items()
    }
    scan_checkpoint = {
        "scan_in_progress": state.scan_in_progress,
        "scan_generation": state.scan_generation,
        "scan_identity": state.scan_identity,
        "scan_root_index": state.scan_root_index,
        "scan_stack": [dict(frame) for frame in state.scan_stack],
        "scan_scope_matched_files": state.scan_scope_matched_files,
        "scan_generation_had_error": state.scan_generation_had_error,
        "continuation_reason": state.continuation_reason,
        "observation_identity": state.observation_identity,
    }
    with state.reading_observations():
        changed_entries, scanned_paths = _collect_changed_entries(
            cfg,
            spec,
            state,
            summary,
            scan_roots=scan_roots,
            states=active_states,
            handled_settings_sources=handled_settings_sources,
            settings_source_reload_results=settings_source_reload_results,
            observation_only=observation_only,
            legacy_screen_retention_reader=legacy_screen_retention_reader,
            screen_control_grant_revoker=screen_control_grant_revoker,
        )
    if (state.scan_generation_had_error and not state.scan_in_progress
        and state.throttle_priority is not None
        and state.throttle_priority_generation != state.scan_generation):
        # A failed completed scan may have hidden the priority in an unreadable
        # directory or stat. Release only the scheduling hint, retaining its
        # observation and the degraded-scan evidence. An unrelated error must
        # not starve a priority actually encountered in this generation.
        state.clear_throttle_priority()
    if state.scan_generation_had_error:
        _mark_scan_incomplete(summary, reason="scan")
    elif state.scan_in_progress:
        _mark_scan_incomplete(
            summary,
            reason=state.continuation_reason or "scan_in_progress",
        )
    # A vault can be replaced while a long budgeted tick is running. Recheck
    # the concrete identity immediately before deriving deletion candidates;
    # a start-of-tick identity is not authority for pruning a different tree.
    identity_errors_before_recheck = state.errors
    recheck_roots = _normalized_scan_roots(
        cfg.vault_path,
        scan_roots,
        state=state,
    )
    identity_after_scan = _scan_identity(
        cfg.vault_path,
        recheck_roots,
        spec.scope_glob,
        state=state,
    )
    if state.errors == identity_errors_before_recheck and state.scan_identity != identity_after_scan:
        _record_scan_error(state)
        summary["scan_identity_changed_during_tick"] = True
    elif state.errors > identity_errors_before_recheck:
        summary["scan_identity_recheck_failed"] = True
    scan_completed = not state.scan_in_progress
    scan_clean = (
        state.errors == errors_before
        and not state.scan_generation_had_error
        and not state.checkpoint_load_error
    )
    missing_paths = (
        state.paths_unseen_in_generation(scanned_paths)
        if scan_completed and scan_clean
        else set()
    )
    removed_runtime_gating_owner_files = sorted(
        Path(path)
        for path in missing_paths
        if is_runtime_gating_owner_path(Path(path))
    )
    pending_runtime_gating_deletions: set[str] = set()
    if removed_runtime_gating_owner_files and not observation_only:
        summary["runtime_gating_owner_file_deletions_in_tick"] = len(removed_runtime_gating_owner_files)
        for rel_path in removed_runtime_gating_owner_files:
            rel_str = str(rel_path)
            settings_delta = handle_settings_detected_delta(
                vault_root=cfg.vault_path,
                rel_path=rel_path,
                previous_values=state.last_settings_runtime_values(rel_str),
                observed_missing=True,
                legacy_screen_retention_reader=legacy_screen_retention_reader,
                screen_control_grant_revoker=screen_control_grant_revoker,
            )
            if settings_delta.errors:
                state.errors += len(settings_delta.errors)
                summary["settings_write_errors_in_tick"] = int(
                    summary.get("settings_write_errors_in_tick", 0)
                ) + len(settings_delta.errors)
            if settings_delta.receipts:
                summary["settings_receipts_in_tick"] = int(
                    summary.get("settings_receipts_in_tick", 0)
                ) + len(settings_delta.receipts)
            if settings_delta.errors or settings_delta.deferred:
                retained_values = settings_delta_state_values(settings_delta)
                if retained_values is not None:
                    _sync_settings_local_state(
                        active_states,
                        rel_str=rel_str,
                        values=retained_values,
                    )
                pending_runtime_gating_deletions.add(rel_str)
            else:
                for active_state in active_states.values():
                    active_state.remove_file(rel_str)

    removed_settings_sources = sorted(
        Path(path)
        for path in missing_paths
        if is_settings_source_path(Path(path))
    )
    pending_settings_source_deletions: set[str] = set()
    if removed_settings_sources and not observation_only:
        summary["settings_source_deletions_in_tick"] = len(
            removed_settings_sources
        )
        if "full_bundle" not in settings_source_reload_results:
            if "full_bundle_snapshot" not in settings_source_reload_results:
                settings_source_reload_results["full_bundle_snapshot"] = (
                    _capture_settings_source_snapshot(
                        vault_root=cfg.vault_path,
                        scan_roots=scan_roots,
                        state=state,
                    )
                )
            removed_delta = handle_settings_source_delta(
                rel_path=removed_settings_sources[0],
                vault_root=cfg.vault_path,
            )
            source_reload_succeeded = removed_delta.reloaded and not removed_delta.errors
            settings_source_reload_results["full_bundle"] = source_reload_succeeded
            if source_reload_succeeded:
                summary["settings_source_reloads_in_tick"] = (
                    int(summary.get("settings_source_reloads_in_tick", 0)) + 1
                )
            if removed_delta.errors:
                state.errors += len(removed_delta.errors)
                summary["settings_source_errors_in_tick"] = len(
                    removed_delta.errors
                )
        else:
            source_reload_succeeded = settings_source_reload_results["full_bundle"] is True

        source_snapshot = settings_source_reload_results.get("full_bundle_snapshot")
        for removed_source in removed_settings_sources:
            rel_str = str(removed_source)
            snapshot_includes_absence = (
                isinstance(source_snapshot, dict)
                and rel_str in source_snapshot
                and source_snapshot[rel_str] is None
            )
            if not source_reload_succeeded or not snapshot_includes_absence:
                pending_settings_source_deletions.add(rel_str)

    if scan_completed and state.scan_scope_matched_files == 0:
        # The scope glob's directory exists, but the tick matched zero
        # content files — the watcher is running but blind (#2988). Settings
        # sources may still be scanned/reloaded outside that content scope.
        state.scope_status = "zero_match"
        summary["scope_status"] = "zero_match"
        _warn_scope_once_per_interval(
            state,
            f"WATCHER_SCOPE_ZERO_MATCH: watcher={spec.name} scope_glob={spec.scope_glob!r} "
            f"matched 0 files across scan_roots={[str(root) for root in scan_roots]}",
            now=now,
            interval=cfg.summary_interval,
        )
    elif scan_completed:
        state.scope_status = "ok"
        summary["scope_status"] = "ok"
    else:
        summary["scope_status"] = state.scope_status

    summary["changed_in_tick"] = len(changed_entries)
    state.changed_detected += len(changed_entries)
    summary["changed_detected"] = state.changed_detected

    emitted_in_tick = 0
    summary["rate_limited_in_tick"] = 0

    action_mappings: Mapping[str, PanelActionMapping] = {}
    panel_auto_exec_enabled = False
    if spec.emit_event == "panel.scan.requested":
        action_mappings = load_panel_action_mappings()
        panel_auto_exec_enabled = _auto_exec_enabled(cfg.vault_path)

    delivery_failed = False
    delivery_observation_identity = state.observation_identity
    committed_observations: dict[str, dict[str, dict[str, Any] | None]] = {}
    for entry in changed_entries:
        rel_path = str(entry.rel_path)
        if observation_only:
            state.mark_scan_generation_seen(rel_path)
            continue
        previous_file_state_raw = state.file_entry(rel_path)
        previous_file_state = (
            dict(previous_file_state_raw)
            if previous_file_state_raw is not None
            else None
        )
        previous_priority = (state.throttle_priority, state.throttle_priority_generation)
        try:
            trace_id = _emit_changed_entry(
                spec=spec,
                cfg=cfg,
                state=state,
                summary=summary,
                entry=entry,
                now=now,
                panel_auto_exec_enabled=panel_auto_exec_enabled,
                action_mappings=action_mappings,
                process_panel_notes_inline=process_panel_notes_inline,
                allow_source_writeback=allow_source_writeback,
                ingest_changed_payload=ingest_changed_payload,
            )
            committed_observations[str(entry.rel_path)] = {
                name: (
                    dict(active_state.file_entry(str(entry.rel_path)))
                    if active_state.file_entry(str(entry.rel_path)) is not None
                    else None
                )
                for name, active_state in active_states.items()
            }
            if not trace_id:
                if (
                    retain_unemitted_observations
                    and spec.emit_event == INGEST_VAULT_CHANGED
                    and not is_settings_control_path(
                        entry.rel_path,
                        configured_system_dir=resolve_vault_system_dir_rel_or_default(
                            cfg.vault_path
                        ),
                    )
                ):
                    state.restore_file_state(rel_path, previous_file_state)
                    summary["rebind_unemitted_observations"] = int(
                        summary["rebind_unemitted_observations"]
                    ) + 1
                continue
            observations = summary["rebind_observations"]
            assert isinstance(observations, list)
            emitted_state = state.file_entry(rel_path) or {}
            observations.append(
                {
                    "relative_path": rel_path,
                    "content_hash": emitted_state.get("hash", entry.digest),
                    "mtime": emitted_state.get("mtime", entry.mtime),
                    "trace_id": trace_id,
                }
            )
            rebind_revision = retain_unemitted_observations
            if (
                isinstance(rebind_revision, int)
                and not isinstance(rebind_revision, bool)
                and rebind_revision > 0
            ):
                state.update_file_state(
                    rel_path,
                    rebind_revision=rebind_revision,
                )
            emitted_in_tick += 1
        except Exception:
            state.throttle_priority, state.throttle_priority_generation = previous_priority
            state.errors += 1
            state.backoff_until = now + spec.backoff_seconds
            summary["backoff_active"] = True
            delivery_failed = True
            break

    if delivery_failed:
        state.scan_in_progress = bool(scan_checkpoint["scan_in_progress"])
        state.scan_generation = int(scan_checkpoint["scan_generation"])
        state.scan_identity = scan_checkpoint["scan_identity"]  # type: ignore[assignment]
        state.scan_root_index = int(scan_checkpoint["scan_root_index"])
        state.scan_stack = [dict(frame) for frame in scan_checkpoint["scan_stack"]]  # type: ignore[arg-type]
        state.scan_scope_matched_files = int(scan_checkpoint["scan_scope_matched_files"])
        state.scan_generation_had_error = bool(scan_checkpoint["scan_generation_had_error"])
        state.continuation_reason = scan_checkpoint["continuation_reason"]  # type: ignore[assignment]
        state.observation_identity = scan_checkpoint["observation_identity"]  # type: ignore[assignment]
        for name, active_state in active_states.items():
            active_state.restore_observations(observation_checkpoints[name])
        for rel_path, state_entries in committed_observations.items():
            for name, entry_state in state_entries.items():
                active_states[name].restore_file_state(rel_path, entry_state)
        if committed_observations:
            # A successful entry establishes the new vault namespace even when
            # a later entry fails. Keep scan and observation identities aligned
            # so the retry does not treat the committed prefix as foreign and
            # emit it a second time.
            state.scan_identity = delivery_observation_identity
            state.observation_identity = delivery_observation_identity
        summary["scan_in_progress"] = state.scan_in_progress
        summary["continuation_reason"] = state.continuation_reason

    summary["emitted_in_tick"] = emitted_in_tick
    summary["intents_emitted"] = state.intents_emitted
    summary["errors"] = state.errors
    summary["errors_in_tick"] = state.errors - errors_before
    summary["scan_generation_had_error"] = state.scan_generation_had_error
    summary["rate_limited"] = state.rate_limited
    summary["enqueue_failures_total"] = state.enqueue_failures_total
    summary["scan_root"] = ",".join(str(root) for root in scan_roots)
    summary["scope_glob"] = spec.scope_glob

    elapsed_ms = max(int((time.time() - tick_start) * 1000), 0)
    summary["tick_ms"] = elapsed_ms
    _apply_guardrails_registry(cfg, state, summary)
    # Deletion handlers run after the initial clean-scan decision. Recompute
    # cleanliness so a failed settings reload cannot authorize pruning the
    # stale observation before the source can be retried on a later tick.
    scan_clean = (
        state.errors == errors_before
        and not state.scan_generation_had_error
        and not state.checkpoint_load_error
    )
    recovering_from_checkpoint_error = (
        scan_completed
        and state.checkpoint_load_error
        and state.errors == errors_before
        and not state.scan_generation_had_error
        and not delivery_failed
    )
    if recovering_from_checkpoint_error:
        # One clean full generation has rebuilt the cursor and sidecar, but
        # this recovery tick still cannot reconcile rows from the discarded
        # checkpoint. Permit reconciliation only on the next clean generation.
        state.checkpoint_load_error = False
    if scan_completed and scan_clean and not delivery_failed and not observation_only:
        # Observation-only recovery must retain absent rows as well as the
        # delivery cursor of present files. Only an ordinary generation can
        # deliver pending removals and then authorize their cleanup.
        # Delivery and guardrail bookkeeping can take long enough for the
        # selected vault to be replaced. Revalidate immediately before prune;
        # the earlier check only authorizes deriving the deletion candidates.
        final_identity_errors = state.errors
        final_recheck_roots = _normalized_scan_roots(
            cfg.vault_path,
            scan_roots,
            state=state,
        )
        final_identity = _scan_identity(
            cfg.vault_path,
            final_recheck_roots,
            spec.scope_glob,
            state=state,
        )
        if state.errors == final_identity_errors and state.scan_identity != final_identity:
            _record_scan_error(state)
            summary["scan_identity_changed_before_prune"] = True
        elif state.errors > final_identity_errors:
            summary["scan_identity_recheck_before_prune_failed"] = True
        if state.errors != errors_before or state.scan_generation_had_error:
            state.observation_status = "degraded"
            summary["observation_status"] = state.observation_status
        summary["errors"] = state.errors
        summary["errors_in_tick"] = state.errors - errors_before
        summary["scan_generation_had_error"] = state.scan_generation_had_error
        scan_clean = (
            state.errors == errors_before and not state.scan_generation_had_error
        )
        if scan_clean:
            if (state.throttle_priority is not None
                and state.throttle_priority_generation != state.scan_generation):
                # A complete, identity-rechecked clean scan is the only
                # authority to retire an absent or out-of-scope priority.
                state.clear_throttle_priority()
            if state._observation_store is not None:
                # Excluded historical companion rows are observations only.
                # Prune them here, never via a source-delete/UUID purge: the note
                # and its continuity file deliberately share identity.
                state.prune_unseen_generation(
                    retain=pending_runtime_gating_deletions
                    | pending_settings_source_deletions
                )
            else:
                state.prune_files(
                    [
                        *scanned_paths,
                        *pending_runtime_gating_deletions,
                        *pending_settings_source_deletions,
                    ]
                )

    return _finalize_spec_tick(cfg, state, summary, tick_start, scan_roots[0] if scan_roots else None, spec.name)


#: MVR-06D: the binding whose lifecycle the current many-binding watcher cycle runs.
_MANY_BINDING_TARGET: ContextVar[str | None] = ContextVar(
    "mvr06d_many_binding_watcher_target", default=None
)


def _many_binding_watcher_supervisor() -> Any:
    """The watcher process supervisor once MVR-06D activated many-binding, else ``None``."""

    from app.instance.background_supervisor import process_background_supervisor
    from app.instance.vault_registry import many_binding_dispatch_enabled

    try:
        supervisor = process_background_supervisor("watcher")
    except Exception:
        return None  # the singleton cycle fails closed on the same registry read
    if supervisor is None or not many_binding_dispatch_enabled(supervisor.registry.load()):
        return None
    return supervisor


def _binding_state_dir(cfg: RegistryConfig, binding_id: str) -> Path:
    digest = hashlib.sha256(binding_id.encode("utf-8")).hexdigest()[:16]
    return cfg.state_dir / "bindings" / digest


@dataclass
class _ManyBindingWatcherState:
    """Per-binding watcher state, cadences, and the last per-binding summaries."""

    states: dict[str, dict[str, WatcherState]] = field(default_factory=dict)
    briefing: dict[str, BriefingTickCadence] = field(default_factory=dict)
    sync: dict[str, SyncTickCadence] = field(default_factory=dict)
    lifecycles: list[dict[str, object]] = field(default_factory=list)


def _run_many_binding_watcher_cycle(
    cfg: RegistryConfig,
    supervisor: Any,
    memory: _ManyBindingWatcherState,
    *,
    now: float,
    process_panel_notes_inline: bool,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
    scheduled_feature_operations: ScheduledFeatureOperations | None = None,
) -> dict[str, dict[str, object]]:
    """MVR-06D: one independent watcher cycle per running binding lifecycle.

    Each binding scans only its own lifecycle root with its own state directory and
    cadences, under its own effect lease, so every emission is stamped by that binding's
    generation. A failed or sealed binding performs no effect this cycle and is reported
    as such; it is never redirected to another binding's root.
    """

    lifecycles = supervisor.reconcile_all()
    memory.lifecycles = [item.health() for item in lifecycles]
    summaries: dict[str, dict[str, object]] = {}
    for lifecycle in lifecycles:
        binding = lifecycle.binding_id
        if binding is None or lifecycle.status != "running" or lifecycle.root is None:
            continue
        binding_cfg = replace(
            cfg,
            vault_path=Path(lifecycle.root),
            state_dir=_binding_state_dir(cfg, binding),
            enable=cfg.enable or _as_bool(env_str("WATCHER_ENABLE")),
        )
        binding_cfg.state_dir.mkdir(parents=True, exist_ok=True)
        states = memory.states.setdefault(
            binding,
            {
                spec.name: _load_registry_state(_state_path(binding_cfg.state_dir, spec.name))
                for spec in cfg.specs
            },
        )
        token = _MANY_BINDING_TARGET.set(binding)
        try:
            cycle = _run_registry_cycle(
                binding_cfg,
                None,
                states=states,
                now=now,
                briefing_cadence=memory.briefing.setdefault(binding, BriefingTickCadence()),
                process_panel_notes_inline=process_panel_notes_inline,
                sync_cadence=memory.sync.setdefault(binding, SyncTickCadence()),
                legacy_screen_retention_reader=legacy_screen_retention_reader,
                screen_control_grant_revoker=screen_control_grant_revoker,
                scheduled_feature_operations=scheduled_feature_operations,
            )
        finally:
            _MANY_BINDING_TARGET.reset(token)
        summaries[binding] = {
            "binding_id": binding,
            "generation": lifecycle.generation,
            "context_id": lifecycle.context.context_id if lifecycle.context else None,
            "watchers": cycle,
        }
    return summaries


def _write_many_binding_heartbeat(
    cfg: RegistryConfig, memory: _ManyBindingWatcherState, *, now: float
) -> None:
    states = {
        f"{spec_name}@{binding}": state
        for binding, by_spec in memory.states.items()
        for spec_name, state in by_spec.items()
    }
    failed = any(item.get("status") == "failed" for item in memory.lifecycles)
    status = "degraded" if failed else _overall_watcher_status(states)
    watchers: dict[str, dict[str, object]] = {}
    for binding, by_spec in memory.states.items():
        for name, payload in _build_watchers_payload(cfg.specs, by_spec).items():
            watchers[f"{name}@{binding}"] = payload
    write_registry_heartbeat(
        path=cfg.heartbeat_path,
        status=status,
        watchers=watchers,
        outbox_path=cfg.outbox_path,
        config_path=cfg.config_path,
        paused=cfg.stop_file.exists(),
        stop_reason=read_stop_reason(cfg.stop_file),
        enqueue_failures_total=sum(state.enqueue_failures_total for state in states.values()),
        now=now,
    )


def _run_registry_cycle(
    cfg: RegistryConfig,
    reconciler: DormantSettingsRebindReconciler | None,
    *,
    states: Mapping[str, WatcherState],
    now: float,
    briefing_cadence: BriefingTickCadence,
    process_panel_notes_inline: bool,
    sync_cadence: SyncTickCadence | None = None,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
    scheduled_feature_operations: ScheduledFeatureOperations | None = None,
) -> dict[str, dict[str, object]]:
    """Run one complete compatibility-aware watcher cycle under the ingress fence."""

    sync_cadence = sync_cadence if sync_cadence is not None else SyncTickCadence()

    with _compatibility_watcher_window(reconciler), ExitStack() as cycle_fence:
        _adopt_idle_selected_binding(cfg, reconciler)
        rebind_cycle = reconciler.begin_cycle(cfg) if reconciler is not None else None
        recovery_mode = rebind_cycle is not None and rebind_cycle.mode == "recovery"
        if recovery_mode:
            # A missing receipt admits one new configured-root scan only. Do not
            # let a checkpoint left by an interrupted prior tick turn that
            # scan into a continuation of historical work; retain observations
            # for idempotent event comparison while restarting the traversal.
            for state in states.values():
                if (
                    state.scan_in_progress
                    and state.continuation_reason == "first_adoption_recovery"
                ):
                    # The fresh recovery generation may span several bounded
                    # ticks; continue that generation until one complete scan
                    # can produce the typed receipt.
                    continue
                state.scan_in_progress = False
                state.scan_root_index = 0
                state.scan_stack = []
                state.scan_scope_matched_files = 0
                state.scan_generation_had_error = False
                state.continuation_reason = None
                state.scope_status = "ok"
                state.observation_status = "healthy-idle"
        if rebind_cycle is not None and rebind_cycle.mode == "stable":
            if rebind_cycle.record.candidate_binding_id is None:
                cfg.enable = False
            else:
                cfg.vault_path = reconciler.candidate_vault_path(rebind_cycle.record)
        _enter_background_lifecycle_fence(cfg, rebind_cycle, cycle_fence)
        for spec in cfg.specs:
            authority = {
                "root": str(cfg.vault_path), "scope": spec.scope_glob,
                "topic": spec.emit_event, "debounce": spec.debounce_ms,
                "rate": spec.rate_limit_per_min,
                "binding": (
                    {"mode": rebind_cycle.mode, "revision": rebind_cycle.record.desired_revision,
                     "prior": rebind_cycle.record.prior_binding_id,
                     "candidate": rebind_cycle.record.candidate_binding_id}
                    if rebind_cycle is not None else None
                ),
            }
            throttle_authority = hashlib.sha256(json.dumps(authority, sort_keys=True).encode()).hexdigest()
            if states[spec.name].throttle_authority != throttle_authority:
                states[spec.name].clear_throttle_priority()
                states[spec.name].throttle_authority = throttle_authority
        rebind_observation_revision = (
            rebind_cycle.record.desired_revision
            if rebind_cycle is not None
            and rebind_cycle.mode in {"prepared", "committed"}
            else None
        )
        handled_settings_sources: set[Path] = set()
        settings_source_reload_results: dict[str, object] = {}
        summaries = {
            spec.name: _run_spec_tick(
                cfg,
                spec,
                states[spec.name],
                now=now,
                states=states,
                process_panel_notes_inline=(
                    process_panel_notes_inline and not recovery_mode
                ),
                allow_source_writeback=(
                    not recovery_mode
                ),
                observation_only=recovery_mode,
                handled_settings_sources=handled_settings_sources,
                settings_source_reload_results=settings_source_reload_results,
                retain_unemitted_observations=rebind_observation_revision,
                legacy_screen_retention_reader=legacy_screen_retention_reader,
                screen_control_grant_revoker=screen_control_grant_revoker,
                ingest_changed_payload=(
                    scheduled_feature_operations.ingest_changed_payload
                    if scheduled_feature_operations is not None else None
                ),
            )
            for spec in cfg.specs
        }
        if rebind_cycle is not None and rebind_cycle.mode == "recovery":
            for spec in cfg.specs:
                state = states[spec.name]
                if state.scan_in_progress:
                    # Persist a recovery-generation marker after the scanner
                    # starts so a bounded incomplete tick can resume this new
                    # generation without being reset on the next tick.
                    state.continuation_reason = "first_adoption_recovery"
                    state.save(_state_path(cfg.state_dir, spec.name))
        if recovery_mode:
            # A first-adoption recovery is deliberately observation-only.  A
            # sparse hook may materialize or enqueue source work, and queued
            # consumers can mutate the vault after this process returns.  Keep
            # every hook deferred until the first stable ordinary cycle.
            deferred_reason = "first_adoption_recovery_observation_only"
            summaries["briefing"] = {
                "triggered": False,
                "reason": deferred_reason,
            }
            summaries["youtube_sync"] = {
                "triggered": False,
                "reason": deferred_reason,
            }
            summaries["journal_review"] = {
                "scanned": 0,
                "materialized": 0,
                "pending": 0,
                "reason": deferred_reason,
            }
        else:
            summaries["briefing"] = _run_briefing_tick(
                cfg,
                now=now,
                cadence=briefing_cadence,
                operation=(
                    scheduled_feature_operations.briefing_tick
                    if scheduled_feature_operations is not None
                    else None
                ),
            )
            summaries["youtube_sync"] = _run_youtube_sync_tick(
                cfg,
                now=now,
                cadence=sync_cadence,
                operation=(
                    scheduled_feature_operations.youtube_sync_tick
                    if scheduled_feature_operations is not None
                    else None
                ),
            )
            summaries["journal_review"] = _run_journal_review_tick(
                cfg,
                operation=(
                    scheduled_feature_operations.journal_review_tick
                    if scheduled_feature_operations is not None
                    else None
                ),
            )
        if reconciler is not None and rebind_cycle is not None:
            receipt = reconciler.finish_cycle(
                rebind_cycle,
                summaries=summaries,
                states=states,
            )
            if receipt is not None and receipt.stage == "completed":
                if rebind_cycle.record.candidate_binding_id is None:
                    cfg.enable = False
                else:
                    cfg.vault_path = reconciler.candidate_vault_path(
                        rebind_cycle.record,
                        heal_identity=not recovery_mode,
                    )
        return summaries


@_single_registry_writer
def run_registry_once(
    config_path: Path,
    *,
    _loaded_config: RegistryConfig | None = None,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
    scheduled_feature_operations: ScheduledFeatureOperations | None = None,
) -> dict[str, dict[str, object]]:
    cfg = _loaded_config or load_registry_config(config_path)
    many = _many_binding_watcher_supervisor()
    if many is not None:
        memory = _ManyBindingWatcherState()
        now = time.time()
        many_summaries = _run_many_binding_watcher_cycle(
            cfg,
            many,
            memory,
            now=now,
            process_panel_notes_inline=True,
            legacy_screen_retention_reader=legacy_screen_retention_reader,
            screen_control_grant_revoker=screen_control_grant_revoker,
            scheduled_feature_operations=scheduled_feature_operations,
        )
        _write_many_binding_heartbeat(cfg, memory, now=now)
        return many_summaries
    reconciler = DormantSettingsRebindReconciler.from_config(cfg)
    states = {
        spec.name: _load_registry_state(_state_path(cfg.state_dir, spec.name))
        for spec in cfg.specs
    }
    now = time.time()
    summaries = _run_registry_cycle(
        cfg,
        reconciler,
        states=states,
        now=now,
        briefing_cadence=BriefingTickCadence(),
        process_panel_notes_inline=True,
        legacy_screen_retention_reader=legacy_screen_retention_reader,
        screen_control_grant_revoker=screen_control_grant_revoker,
        scheduled_feature_operations=scheduled_feature_operations,
    )
    enqueue_failures_total = sum(state.enqueue_failures_total for state in states.values())
    write_registry_heartbeat(
        path=cfg.heartbeat_path,
        status=_overall_watcher_status(states),
        watchers=_build_watchers_payload(cfg.specs, states),
        outbox_path=cfg.outbox_path,
        vault_path=cfg.vault_path,
        config_path=cfg.config_path,
        paused=cfg.stop_file.exists(),
        stop_reason=read_stop_reason(cfg.stop_file),
        enqueue_failures_total=enqueue_failures_total,
        now=now,
    )
    return summaries


def _summary_count(summary: Mapping[str, object], key: str) -> int:
    value = summary.get(key)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def _cycle_was_idle(summaries: Mapping[str, Mapping[str, object]]) -> bool:
    """True when no watcher saw a change, emitted, erred or had a bad tick (#6811)."""

    for summary in summaries.values():
        if (
            _summary_count(summary, "changed_in_tick")
            or _summary_count(summary, "emitted_in_tick")
            or _summary_count(summary, "errors_in_tick")
            or summary.get("bad_tick")
        ):
            return False
    return True


def _idle_backoff_sleep(cfg: RegistryConfig, idle_cycles: int) -> float:
    """``tick_sleep_seconds`` doubled per consecutive idle cycle, capped (#6811)."""

    base = cfg.tick_sleep_seconds
    if idle_cycles <= 0:
        return base
    cap = max(cfg.idle_max_sleep_seconds, base)
    return min(base * (2 ** min(idle_cycles, 32)), cap)


@_single_registry_writer
def run_registry_forever(
    config_path: Path,
    *,
    max_ticks: int | None = None,
    _loaded_config: RegistryConfig | None = None,
    legacy_screen_retention_reader: Callable[[VaultContext], tuple[bool, Any]] | None = None,
    screen_control_grant_revoker: Callable[..., None] | None = None,
    scheduled_feature_operations: ScheduledFeatureOperations | None = None,
) -> None:
    cfg = _loaded_config or load_registry_config(config_path)
    many = _many_binding_watcher_supervisor()
    if many is not None:
        # MVR-06D: one independent cycle per binding lifecycle; settings are resolved per
        # binding context, never compiled process-globally from one binding's root.
        memory = _ManyBindingWatcherState()
        tick_limit = max_ticks if max_ticks is not None and max_ticks > 0 else None
        tick = 0
        idle_cycles = 0
        while True:
            now = time.time()
            binding_summaries = _run_many_binding_watcher_cycle(
                cfg,
                many,
                memory,
                now=now,
                process_panel_notes_inline=False,
                legacy_screen_retention_reader=legacy_screen_retention_reader,
                screen_control_grant_revoker=screen_control_grant_revoker,
                scheduled_feature_operations=scheduled_feature_operations,
            )
            _write_many_binding_heartbeat(cfg, memory, now=now)
            tick += 1
            if tick_limit is not None and tick >= tick_limit:
                return
            cycle_idle = all(
                _cycle_was_idle(watchers)
                for item in binding_summaries.values()
                if isinstance(watchers := item.get("watchers"), dict)
            )
            idle_cycles = idle_cycles + 1 if cycle_idle else 0
            time.sleep(_idle_backoff_sleep(cfg, idle_cycles))
    reconciler = DormantSettingsRebindReconciler.from_config(cfg)
    idle_without_binding = False
    with _compatibility_watcher_window(reconciler):
        _adopt_idle_selected_binding(cfg, reconciler)
        startup_rebind_cycle = (
            reconciler.begin_cycle(cfg) if reconciler is not None else None
        )
        if startup_rebind_cycle is not None and startup_rebind_cycle.mode == "stable":
            # A fresh watcher process may still boot from the old environment
            # binding.  Resolve the completed durable candidate before startup
            # ingestion or the first scan, so restart cannot observe old-root work.
            if startup_rebind_cycle.record.candidate_binding_id is None:
                cfg.enable = False
                idle_without_binding = True
            else:
                cfg.vault_path = reconciler.candidate_vault_path(startup_rebind_cycle.record)
        elif (
            startup_rebind_cycle is not None
            and startup_rebind_cycle.mode == "refused"
            and reconciler is not None
            and reconciler.cleared_before(startup_rebind_cycle.record)
        ):
            # A restart during a post-CLEAR selection of another root: the boot env root
            # is the cleared vault, so stay idle exactly like the long-lived loop.
            cfg.enable = False
            idle_without_binding = True
        if startup_rebind_cycle is None or startup_rebind_cycle.mode not in {
            "prepared",
            "committed",
            "recovery",
        }:
            from app.instance.background_supervisor import durable_background_root

            durable, durable_root = durable_background_root()
            if durable and durable_root is None:
                # MVR-06B: durable empty intent never compiles the boot env root.
                idle_without_binding = True
            elif durable and durable_root is not None:
                cfg.vault_path = durable_root
        # `watcher run` is the production entrypoint.  Compile its bound vault at
        # boot just as API and worker do; the registry config is authoritative for
        # this process and need not depend on VAULT_ROOT being set separately.
        # A durably cleared binding has no vault to compile: the boot env root is
        # the cleared vault, so recompiling it would resurrect its settings.
        if not idle_without_binding:
            try:
                from app.settings.ingestion import ingest_settings

                ingest_settings(
                    reason="registry_watcher_startup",
                    vault_root=cfg.vault_path,
                )
            except Exception as exc:  # pragma: no cover - defensive; ingestion degrades
                logger.warning("Settings ingestion at registry watcher startup failed: %s", exc)
    states = {
        spec.name: _load_registry_state(_state_path(cfg.state_dir, spec.name))
        for spec in cfg.specs
    }
    tick_limit = max_ticks if max_ticks is not None and max_ticks > 0 else None
    briefing_cadence = BriefingTickCadence()
    sync_cadence = SyncTickCadence()

    tick = 0
    idle_cycles = 0
    while True:
        now = time.time()
        summaries = _run_registry_cycle(
            cfg,
            reconciler,
            states=states,
            now=now,
            briefing_cadence=briefing_cadence,
            process_panel_notes_inline=False,
            sync_cadence=sync_cadence,
            legacy_screen_retention_reader=legacy_screen_retention_reader,
            screen_control_grant_revoker=screen_control_grant_revoker,
            scheduled_feature_operations=scheduled_feature_operations,
        )
        enqueue_failures_total = sum(state.enqueue_failures_total for state in states.values())
        write_registry_heartbeat(
            path=cfg.heartbeat_path,
            status=_overall_watcher_status(states),
            watchers=_build_watchers_payload(cfg.specs, states),
            outbox_path=cfg.outbox_path,
            vault_path=cfg.vault_path,
            config_path=cfg.config_path,
            paused=cfg.stop_file.exists(),
            stop_reason=read_stop_reason(cfg.stop_file),
            enqueue_failures_total=enqueue_failures_total,
            now=now,
        )
        if cfg.summary_interval > 0:
            for spec in cfg.specs:
                state = states[spec.name]
                should_log = (
                    state.last_summary_at is None
                    or now - state.last_summary_at >= cfg.summary_interval
                )
                if should_log:
                    summary = summaries[spec.name]
                    backoff_active = bool(summary.get("backoff_active"))
                    print(
                        _summary_line(
                            spec.name,
                            state,
                            backoff_active=backoff_active,
                            tick_sleep_seconds=cfg.tick_sleep_seconds,
                        )
                    )
                    state.last_summary_at = now
                    state.save(_state_path(cfg.state_dir, spec.name))
        tick += 1
        if tick_limit is not None and tick >= tick_limit:
            break
        idle_cycles = idle_cycles + 1 if _cycle_was_idle(summaries) else 0
        dynamic_sleep = max((state.dynamic_sleep_seconds or 0.0) for state in states.values())
        sleep_seconds = max(_idle_backoff_sleep(cfg, idle_cycles), dynamic_sleep)
        time.sleep(sleep_seconds)


def _run_briefing_tick(
    cfg: RegistryConfig,
    *,
    now: float,
    cadence: BriefingTickCadence,
    operation: Callable[..., Any] | None = None,
) -> dict[str, object]:
    """Run the sparse Daily Briefing hook once per registry cycle."""

    if not cfg.enable:
        return {"triggered": False, "reason": "watcher_disabled"}
    if cfg.stop_file.exists():
        return {"triggered": False, "reason": "watcher_paused"}
    if operation is None:
        return {"triggered": False, "reason": "feature_not_composed"}
    if not cadence.claim_if_due(now=now):
        return {"triggered": False, "reason": "cadence_not_due"}
    try:
        context = VaultManager().validate_vault(cfg.vault_path)
        result = operation(
            vault_context=context,
            now=datetime.fromtimestamp(now, tz=timezone.utc),
        )
        return {
            "triggered": result.triggered,
            "reason": result.reason,
            "date": result.briefing_date.isoformat(),
        }
    except Exception as exc:
        logger.exception("daily briefing scheduled tick failed")
        return {"triggered": False, "reason": "generation_failed", "error": str(exc)}


def _run_youtube_sync_tick(
    cfg: RegistryConfig,
    *,
    now: float,
    cadence: SyncTickCadence,
    operation: Callable[..., Any] | None = None,
) -> dict[str, object]:
    """Run the sparse YouTube source-sync hook once per registry cycle (YSS-06).

    Gated by BOTH `youtubeSync.enabled` (vault-shared intent) and
    `youtubeSync.runnerEnabled` (vault-local machine binding): two machines
    sharing a vault must not both poll, so intent alone is never enough. Both
    false means zero work and zero egress — the gates are checked before the
    scheduler is even constructed, so a disabled runner never touches the lease.

    This function reads neither key itself. The supplied feature operation
    resolves both through its governed settings accessor, which fails closed
    to the safe default on unreceipted disk input.

    Exception-isolated like the relevance tick: a sync failure can never break
    vault watching, which is the tick host's actual job.
    """

    if not cfg.enable:
        return {"triggered": False, "reason": "watcher_disabled"}
    if cfg.stop_file.exists():
        return {"triggered": False, "reason": "watcher_paused"}
    if operation is None:
        return {"triggered": False, "reason": "feature_not_composed"}
    if not cadence.claim_if_due(now=now):
        return {"triggered": False, "reason": "cadence_not_due"}
    try:
        context = VaultManager().validate_vault(cfg.vault_path)
        if context.status != "selected" or not context.active_vault_path:
            return {"triggered": False, "reason": "vault_not_selected"}

        # `now` is the cycle's cadence timestamp, possibly old after scans or
        # briefing. Lease ownership must use the clock at actual tick entry.
        outcome = operation(vault_context=context)
        return {"triggered": outcome.reason == "ran", **outcome.as_dict()}
    except Exception as exc:
        logger.exception("youtube source sync tick failed")
        return {"triggered": False, "reason": "sync_failed", "error": str(exc)}


def _run_journal_review_tick(
    cfg: RegistryConfig,
    *,
    operation: Callable[..., Any] | None = None,
) -> dict[str, object]:
    """Advance durable checked journal intent on every production watcher cycle."""

    if not cfg.enable:
        return {"scanned": 0, "reason": "watcher_disabled"}
    if cfg.stop_file.exists():
        return {"scanned": 0, "reason": "watcher_paused"}
    if operation is None:
        return {"scanned": 0, "reason": "feature_not_composed"}
    try:
        context = VaultManager().validate_vault(cfg.vault_path)
        if context.status != "selected" or not context.active_vault_path:
            return {"scanned": 0, "reason": "vault_not_selected"}
        override = os.getenv("JOURNAL_REVIEW_OUTBOX_PATH", "").strip()
        receipt_path = (
            Path(override).expanduser()
            if override
            else cfg.state_dir / "journal-review-outbox.jsonl"
        )
        result = operation(
            vault_context=context,
            outbox_path=receipt_path,
        )
        return {
            "scanned": len(result.scanned_dates),
            "materialized": result.materialized,
            "pending": result.pending,
            "reason": "processed",
        }
    except Exception as exc:
        # The checked candidate remains the pending authority. Surface the
        # failure and let the next production watcher cycle retry it.
        logger.exception("journal review production tick failed")
        return {
            "scanned": 0,
            "materialized": 0,
            "pending": 1,
            "reason": "processing_failed",
            "error": str(exc),
        }


__all__ = [
    "WatcherSpec",
    "BriefingTickCadence",
    "SyncTickCadence",
    "RegistryConfig",
    "load_registry_config",
    "run_registry_once",
    "run_registry_forever",
]
