"""Read-only YouTube Source Sync health and status projection.

YSS-09 deliberately keeps the operator surfaces as projections over the
existing account, source, queue, quota, and scheduler state stores.  This
module is the small shared seam used by ``/api/status`` and the CLI doctor;
it does not create a new persistence channel and it never returns secret
material.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from app.knowledge_acquisition.youtube_token_store import RuntimeSecretLookup

from app.config.environment import active_environment

RUNNER_STALE_SECONDS = 600
_DEFAULT_GATES = {
    "youtubeSync.enabled": False,
    "youtubeSync.runnerEnabled": False,
}


def _safe_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    text = str(value).strip()
    return text or None


def _parse_time(value: Any) -> datetime | None:
    text = _safe_iso(value)
    if not text:
        return None
    try:
        result = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def _setting_value(settings: Mapping[str, Any], key: str, default: bool = False) -> bool:
    value = settings.get(key, default)
    value = getattr(value, "value", value)
    return value if isinstance(value, bool) else default


def resolve_active_vault_context() -> Any:
    """Resolve the vault context for this read without selecting a vault.

    Returns the process's already-bound context when there is one. Otherwise
    the persisted last-active vault is only classified, write-free
    (``heal_identity=False``): no ``select_vault``, settings rebind, remembered
    selection, change event or app-local settings file creation. An absent or
    unreadable selection returns ``None`` so the accepted gates fail closed.
    """

    try:
        from app.vault.manager import get_vault_manager

        manager = get_vault_manager()
        context = manager.context
        if getattr(context, "status", None) != "none":
            return context
        settings = manager.app_local_store.load_if_present()
        if settings is None:
            return None
        ref = settings.last_active_vault_ref
        item = settings.known_vaults.get(ref) if ref else None
        if item is None:
            return None
        return manager.validate_vault(
            Path(item.path), heal_identity=False, require_persisted_identity=True
        )
    except Exception:
        return None


def _accepted_gates(vault_context: Any = None) -> dict[str, bool] | None:
    """Read the existing accepted settings seam; ``None`` when it is unreadable.

    The seam itself falls back to closed defaults when the vault is not usable
    or its receipt log is missing. That is safe for the runner, but a status
    must not show it as the owner's deliberate pause.
    """

    if (
        getattr(vault_context, "status", None) != "selected"
        or not getattr(vault_context, "active_vault_id", None)
        or not getattr(vault_context, "local_instance_id", None)
    ):
        return None
    try:
        from app.events.outbox import default_outbox_path
        from app.vault.settings_service import SettingsService

        if not default_outbox_path().is_file():
            return None
        accepted = SettingsService().resolve_accepted_runtime_gating(vault_context)
    except Exception:
        return None
    values = dict(_DEFAULT_GATES)
    for key in values:
        values[key] = _setting_value(accepted, key, values[key])
    return values


def _list_rows(store: Any) -> tuple[Any, ...] | None:
    """Read every row; ``None`` means the store could not be read (not empty)."""

    if store is None:
        return None
    try:
        rows = store.list_all()
    except Exception:
        return None
    return tuple(rows or ())


def _reason(error: Any) -> str | None:
    if isinstance(error, Mapping):
        value = error.get("reason_code")
        return str(value).strip() if value else None
    return None


def _safe_error(error: Any) -> dict[str, str] | None:
    """Keep stored errors bounded to the contract reason and timestamp."""

    if not isinstance(error, Mapping):
        return None
    reason = _reason(error)
    if not reason:
        return None
    return {
        "reason_code": reason,
        "at": _safe_iso(error.get("at")) or "",
    }


def _auth_unavailable(reason_code: str = "auth_unavailable") -> dict[str, Any]:
    return {
        "status": "degraded",
        "reason_code": reason_code,
        "binding_id": None,
        "token_record_present": False,
        "token_store_key_present": False,
    }


def _auth_projection(
    account_store: Any, token_store: Any, runtime_secret_lookup: RuntimeSecretLookup | None = None
) -> dict[str, Any]:
    # An unreadable binding store or token state (malformed, or legacy state
    # awaiting migration) is reported as unavailable, never as "no account".
    bindings = _list_rows(account_store)
    if bindings is None or token_store is None:
        return _auth_unavailable()
    if len(bindings) > 1:
        # Same verdict as `youtube-auth status`: never pick one silently.
        return _auth_unavailable("ambiguous_bindings")
    binding = bindings[0] if bindings else None
    binding_id = getattr(binding, "account_binding_id", None)
    state = getattr(binding, "state", None) if binding is not None else None
    reason_code = getattr(binding, "reason_code", None) if binding is not None else "auth_missing"
    try:
        token_record_present = bool(binding_id and token_store.has_record(binding_id))
    except Exception:
        return _auth_unavailable()

    # Checking key validity is intentionally boolean.  The key itself is
    # never copied into this projection, a log message, or a receipt.
    key_present = False
    try:
        from app.knowledge_acquisition.youtube_token_store import resolve_token_store_key

        resolve_token_store_key(runtime_secret_lookup=runtime_secret_lookup)
        key_present = True
    except Exception:
        pass

    if binding is None:
        status = "degraded"
        reason_code = "auth_missing"
    elif state == "connected" and token_record_present and key_present:
        # A record and a key are not a usable token: the binder status decrypts
        # it, so malformed or wrongly keyed state cannot project as connected.
        try:
            from app.knowledge_acquisition.youtube_oauth import youtube_account_status

            view = youtube_account_status(
                str(binding_id), binding_store=account_store, token_store=token_store
            )
        except Exception:
            return _auth_unavailable()
        status = "connected" if view.get("status") == "connected" else "degraded"
        reason_code = None if status == "connected" else view.get("reason_code") or "auth_missing"
    else:
        status = "degraded"
        if state != "connected" and not reason_code:
            reason_code = "auth_missing"
        elif state == "connected" and not token_record_present:
            reason_code = "auth_missing"
        elif state == "connected" and not key_present:
            reason_code = "auth_key_missing"

    return {
        "status": status,
        "reason_code": reason_code,
        "binding_id": str(binding_id) if binding_id else None,
        "token_record_present": token_record_present,
        "token_store_key_present": key_present,
    }


def _quota_projection(quota_store: Any) -> dict[str, Any]:
    try:
        from app.knowledge_acquisition.youtube_api_client import DEFAULT_QUOTA_BUDGET

        quota = dict(quota_store.status(DEFAULT_QUOTA_BUDGET))
    except Exception:
        quota = {
            "spent_today": None,
            "budget": None,
            "exhausted": False,
            "available": False,
        }
    spent = quota.get("spent_today")
    budget = quota.get("budget")
    exhausted = bool(quota.get("exhausted"))
    remaining = None
    if isinstance(spent, int) and isinstance(budget, int):
        remaining = max(budget - spent, 0)
    return {
        "spent_today": spent,
        "budget": budget,
        "remaining": remaining,
        "exhausted": exhausted,
        "available": quota.get("available", True),
    }


def _health_contract_projection() -> dict[str, Any]:
    """Reuse the existing outbox dead-letter health-contract calculation.

    The contract falls back from the DB outbox to the JSONL audit tail, which
    has no delivery state; unless the backend is memory, that fallback is
    missing data, not a pass.
    """
    try:
        from app.health_contract import dead_letter_snapshot

        snapshot = dead_letter_snapshot(read_only=True)
        if snapshot.get("dead_letter_status") not in {"pass", "warn"}:
            raise RuntimeError("dead-letter signal unavailable")
        if snapshot.get("source") != "db_outbox" and snapshot.get("backend") != "memory":
            raise RuntimeError("dead-letter signal unavailable")
        return {
            "dead_lettered_count": snapshot.get("dead_lettered_count"),
            "oldest_undelivered_age_seconds": snapshot.get("oldest_undelivered_age_seconds"),
            "dead_letter_status": snapshot.get("dead_letter_status"),
        }
    except Exception:
        return {
            "dead_lettered_count": None,
            "oldest_undelivered_age_seconds": None,
            "dead_letter_status": "unavailable",
        }


def collect_youtube_sync_status(
    *,
    now: datetime | None = None,
    vault_context: Any = None,
    source_registry: Any = None,
    request_store: Any = None,
    account_store: Any = None,
    token_store: Any = None,
    quota_store: Any = None,
    sync_state: Any = None,
    runner_stale_seconds: int = RUNNER_STALE_SECONDS,
    gates: Mapping[str, Any] | None = None,
    runtime_secret_lookup: RuntimeSecretLookup | None = None,
) -> dict[str, Any]:
    """Return one bounded, secret-free, read-only sync projection.

    Collaborators are optional so tests can inject the memory backends without
    changing production composition. Runtime construction is lazy and
    read-only: no schema DDL, OAuth state migration or write. A collaborator
    that cannot be built or read adds a ``*_unavailable`` reason code, so
    missing data can never project as ``connected``; failures still degrade
    this optional diagnostic instead of breaking `/healthz` or `/api/status`.
    """

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    accepted_gates = dict(gates) if gates is not None else _accepted_gates(vault_context)
    effective_gates = accepted_gates if accepted_gates is not None else dict(_DEFAULT_GATES)
    enabled = _setting_value(effective_gates, "youtubeSync.enabled")
    runner_enabled = _setting_value(effective_gates, "youtubeSync.runnerEnabled")

    if source_registry is None:
        try:
            from app.knowledge_acquisition.source_registry import SourceRegistry

            source_registry = SourceRegistry.for_runtime_read_only()
        except Exception:
            source_registry = None
    if request_store is None:
        try:
            from app.knowledge_acquisition.acquisition_requests import AcquisitionRequests

            request_store = AcquisitionRequests.for_runtime(read_only=True)
        except Exception:
            request_store = None
    if account_store is None:
        try:
            from app.knowledge_acquisition.youtube_account_binding import AccountBindingStore

            account_store = AccountBindingStore.for_runtime(read_only=True)
        except Exception:
            account_store = None
    if token_store is None:
        try:
            from app.knowledge_acquisition.youtube_token_store import YouTubeTokenStore

            token_store = YouTubeTokenStore(
                read_only=True, runtime_secret_lookup=runtime_secret_lookup
            )
        except Exception:
            token_store = None
    if quota_store is None:
        try:
            from app.knowledge_acquisition.youtube_api_client import YouTubeQuotaStore

            quota_store = YouTubeQuotaStore.for_runtime(read_only=True)
        except Exception:
            quota_store = None
    if sync_state is None:
        try:
            from app.knowledge_acquisition.sync_state import for_runtime

            sync_state = for_runtime(read_only=True)
        except Exception:
            sync_state = None

    source_rows = _list_rows(source_registry)
    request_rows = _list_rows(request_store)
    sources = source_rows or ()
    requests = request_rows or ()
    enabled_sources = tuple(row for row in sources if bool(getattr(row, "enabled", False)))
    source_errors = tuple(
        error
        for row in sources
        for error in (_safe_error(getattr(row, "last_error", None)),)
        if error is not None
    )
    pending = tuple(row for row in requests if getattr(row, "status", None) == "pending")
    in_progress = tuple(row for row in requests if getattr(row, "status", None) == "in_progress")
    dead_lettered = tuple(row for row in requests if getattr(row, "status", None) == "dead_lettered")
    queue_depth = len(pending) + len(in_progress)

    auth = _auth_projection(account_store, token_store, runtime_secret_lookup)
    quota = _quota_projection(quota_store) if quota_store is not None else {
        "spent_today": None,
        "budget": None,
        "remaining": None,
        "exhausted": False,
        "available": False,
    }
    health_contract = _health_contract_projection()
    unavailable: list[str] = []
    if accepted_gates is None:
        unavailable.append("settings_unavailable")
    if source_rows is None:
        unavailable.append("sources_unavailable")
    if request_rows is None:
        unavailable.append("queue_unavailable")
    if not quota.get("available", True):
        unavailable.append("quota_unavailable")
    if health_contract.get("dead_letter_status") == "unavailable":
        unavailable.append("dead_letters_unavailable")

    tick: dict[str, Any] | None = None
    sync_state_readable = sync_state is not None
    if sync_state is not None:
        try:
            tick_value = sync_state.get("last_tick")
            tick = dict(tick_value) if isinstance(tick_value, Mapping) else None
        except Exception:
            sync_state_readable = False
    last_tick_at = _safe_iso((tick or {}).get("at"))
    tick_time = _parse_time(last_tick_at)
    staleness = None if tick_time is None else max(0, int((moment - tick_time).total_seconds()))
    runner_offline = bool(
        enabled
        and runner_enabled
        and (tick_time is None or (staleness is not None and staleness > runner_stale_seconds))
    )

    last_success_values = []
    for row in sources:
        parsed_success = _parse_time(getattr(row, "last_success_at", None))
        if parsed_success is not None:
            last_success_values.append(parsed_success)
    last_success = max(last_success_values).isoformat() if last_success_values else None
    next_due_values: list[datetime] = []
    try:
        from app.knowledge_acquisition.sync_scheduler import backoff_delay_seconds, resolve_cadence_seconds

        for row in enabled_sources:
            last_attempt = _parse_time(getattr(row, "last_attempt_at", None))
            if last_attempt is not None:
                failures = 0
                if sync_state is not None:
                    try:
                        backoff = sync_state.get(f"backoff:{getattr(row, 'binding_id', '')}")
                        if isinstance(backoff, Mapping):
                            candidate = backoff.get("consecutive_failures")
                            if isinstance(candidate, int) and candidate > 0:
                                failures = candidate
                    except Exception:
                        sync_state_readable = False
                next_due_values.append(
                    last_attempt.replace()
                    + timedelta(
                        seconds=resolve_cadence_seconds(row)
                        + backoff_delay_seconds(failures)
                    )
                )
            else:
                next_due_values.append(moment)
    except Exception:
        pass
    next_due = min(next_due_values).isoformat() if next_due_values else None

    if not sync_state_readable:
        unavailable.append("runner_state_unavailable")
        next_due = None  # computed without the stored backoff, so not known

    reason_codes: list[str] = []
    if not enabled or not runner_enabled:
        reason_codes.append("paused")
    if auth.get("reason_code"):
        reason_codes.append(str(auth["reason_code"]))
    if quota.get("exhausted"):
        reason_codes.append("quota_exhausted")
    if runner_offline:
        reason_codes.append("runner_offline")
    if dead_lettered:
        reason_codes.append("dead_letters_present")
    if (
        health_contract.get("dead_letter_status") == "warn"
        and "dead_letters_present" not in reason_codes
    ):
        # The count is historical context; the existing health contract owns
        # whether it currently breaches its configured threshold.
        reason_codes.append("dead_letters_present")
    for error in source_errors:
        code = error.get("reason_code")
        if code and code not in reason_codes:
            reason_codes.append(code)
    reason_codes.extend(code for code in unavailable if code not in reason_codes)

    if runner_offline:
        state = "offline"
    elif not enabled or not runner_enabled:
        state = "paused"
    elif reason_codes:
        state = "degraded"
    else:
        state = "connected"

    # An unreadable store has no counts; zero would read as "empty".
    def counted(value: int, rows: tuple[Any, ...] | None) -> int | None:
        return value if rows is not None else None

    sources_payload = {
        "total": counted(len(sources), source_rows),
        "enabled": counted(len(enabled_sources), source_rows),
        "degraded": counted(len(source_errors), source_rows),
        "next_due_at": next_due,
    }
    queue_payload = {
        "depth": counted(queue_depth, request_rows),
        "pending": counted(len(pending), request_rows),
        "in_progress": counted(len(in_progress), request_rows),
        "dead_letters": counted(len(dead_lettered), request_rows),
        "oldest_pending_at": min(
            (getattr(row, "requested_at", "") for row in pending),
            default=None,
        ),
        "health_contract_dead_letters": health_contract["dead_lettered_count"],
        "oldest_undelivered_age_seconds": health_contract["oldest_undelivered_age_seconds"],
    }
    return {
        "status": state,
        "ok": state == "connected",
        "reason_code": reason_codes[0] if reason_codes else None,
        "reason_codes": reason_codes,
        "enabled": enabled,
        "runner_enabled": runner_enabled,
        "auth": auth,
        "auth_status": auth.get("status"),
        "auth_reason_code": auth.get("reason_code"),
        "token_store_key_present": auth.get("token_store_key_present", False),
        "sources": sources_payload,
        "sources_total": sources_payload["total"],
        "sources_enabled": sources_payload["enabled"],
        "sources_degraded": sources_payload["degraded"],
        "queue": queue_payload,
        "queue_depth": queue_payload["depth"],
        "dead_letters": queue_payload["dead_letters"],
        "health_contract": health_contract,
        "quota": quota,
        "last_tick_at": last_tick_at,
        "last_success_at": last_success,
        "latest_error": source_errors[-1] if source_errors else None,
        "runner_offline": runner_offline,
        "staleness_seconds": staleness,
        "channel": active_environment(),
        "channel_database": active_environment(),
        "suggested_actions": _suggested_actions(reason_codes),
    }


def unavailable_youtube_sync_status() -> dict[str, Any]:
    return {
        "status": "degraded",
        "ok": False,
        "reason_code": "status_unavailable",
        "reason_codes": ["status_unavailable"],
        "enabled": False,
        "runner_enabled": False,
        "runner_offline": False,
        "sources": {"total": None, "enabled": None, "degraded": None, "next_due_at": None},
        "sources_total": None,
        "sources_enabled": None,
        "sources_degraded": None,
        "queue": {"depth": None, "pending": None, "in_progress": None, "dead_letters": None},
        "queue_depth": None,
        "dead_letters": None,
        "quota": {"spent_today": None, "budget": None, "remaining": None, "exhausted": False, "available": False},
        "suggested_actions": [],
    }


def read_youtube_sync_status(
    *, runtime_secret_lookup: RuntimeSecretLookup | None = None
) -> dict[str, Any]:
    """The one production read of the YSS-09 projection (status API and CLI).

    Resolves the vault context without selecting one and never raises: an
    unexpected failure is a bounded, secret-free ``status_unavailable``.
    """

    try:
        return collect_youtube_sync_status(
            vault_context=resolve_active_vault_context(), runtime_secret_lookup=runtime_secret_lookup
        )
    except Exception:
        return unavailable_youtube_sync_status()


def _suggested_actions(reason_codes: list[str]) -> list[dict[str, str]]:
    actions: list[dict[str, str]] = []
    if any(code in reason_codes for code in {"auth_missing", "auth_expired", "auth_revoked", "auth_disconnected"}):
        actions.append({"reason_code": next(code for code in reason_codes if code in {"auth_missing", "auth_expired", "auth_revoked", "auth_disconnected"}), "command_hint": "youtube-auth connect"})
    if "auth_key_missing" in reason_codes:
        actions.append({"reason_code": "auth_key_missing", "command_hint": "Provision YOUTUBE_TOKEN_STORE_KEY per the YouTube OAuth runbook"})
    if "quota_exhausted" in reason_codes:
        actions.append({"reason_code": "quota_exhausted", "command_hint": "youtube-sync run"})
    if "runner_offline" in reason_codes:
        actions.append({"reason_code": "runner_offline", "command_hint": "youtube-sync run"})
    if "dead_letters_present" in reason_codes:
        actions.append({"reason_code": "dead_letters_present", "command_hint": "youtube-sync run"})
    return actions


__all__ = [
    "RUNNER_STALE_SECONDS",
    "collect_youtube_sync_status",
    "read_youtube_sync_status",
    "resolve_active_vault_context",
    "unavailable_youtube_sync_status",
]
