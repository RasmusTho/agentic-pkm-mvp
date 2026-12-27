"""``youtube-sync`` CLI group (YSS-10 status portion, #6605).

``python -m app.cli youtube-sync status [--json]`` is a thin read-only view of
the one YSS-09 projection, :func:`read_youtube_sync_status`
(``app/knowledge_acquisition/sync_observability.py``), the same read
``/api/status`` uses. That read opens every store read-only (no schema DDL, no
OAuth state migration) and never selects a vault; this command adds no status
authority of its own and never syncs, retries, calls a provider or writes.

Output is secret-free by construction (INV-YSS-5): only the keys below are
projected, each value is type-checked, and every reason code outside the known
set is reported as ``unknown_reason``, never echoed. Binding ids, token-store
posture and raw error detail are never emitted. The read runs with logging
off, because the stores below it log connection errors (DSN text, paths) to
stderr; their failures are reported here as reason codes instead.

Exit status: 0 when the projection is ``connected``, or when the settings were
read and deliberately pause sync with nothing else wrong (the same rule as the
``health`` doctor check); 1 for anything else, including unavailable data.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import click

from app.cli.youtube_sources import KNOWN_LAST_ERROR_REASON_CODES

STATES: frozenset[str] = frozenset({"connected", "paused", "offline", "degraded"})

# Reason codes the projection itself produces, plus every source error code a
# production writer stores.
KNOWN_REASON_CODES: frozenset[str] = KNOWN_LAST_ERROR_REASON_CODES | frozenset(
    {
        "paused",
        "runner_offline",
        "dead_letters_present",
        "status_unavailable",
        "ambiguous_bindings",
        "auth_unavailable",
        "settings_unavailable",
        "runner_state_unavailable",
        "sources_unavailable",
        "queue_unavailable",
        "quota_unavailable",
        "dead_letters_unavailable",
    }
)

UNKNOWN_REASON = "unknown_reason"

KNOWN_HINTS: frozenset[str] = frozenset(
    {
        "youtube-auth connect",
        "Provision YOUTUBE_TOKEN_STORE_KEY per the YouTube OAuth runbook",
    }
)


def _reason(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in KNOWN_REASON_CODES else UNKNOWN_REASON


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bool(value: Any) -> bool:
    return value is True


def _timestamp(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        # Re-rendered, never echoed: the parser accepts any separator character.
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def _section(payload: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = payload.get(key)
    return value if isinstance(value, Mapping) else {}


def _command_hint(value: Any) -> str | None:
    # Only hints an operator can act on today; `youtube-sync run` is not delivered.
    return value if isinstance(value, str) and value in KNOWN_HINTS else None


def project_status(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Select the stable, safe key set from one projection payload."""

    state = payload.get("status")
    status = state if isinstance(state, str) and state in STATES else "degraded"
    reasons = payload.get("reason_codes")
    reason_codes: list[str] = []
    for code in reasons if isinstance(reasons, list) else []:
        safe = _reason(code)
        if safe is not None and safe not in reason_codes:
            reason_codes.append(safe)
    if status != "connected" and not reason_codes:
        reason_codes.append(UNKNOWN_REASON)
    auth = _section(payload, "auth")
    sources = _section(payload, "sources")
    queue = _section(payload, "queue")
    quota = _section(payload, "quota")
    actions = payload.get("suggested_actions")
    suggested = []
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, Mapping):
            hint = _command_hint(action.get("command_hint"))
            if hint is not None:
                suggested.append({"reason_code": _reason(action.get("reason_code")), "command_hint": hint})
    return {
        "status": status,
        "ok": status == "connected" and not reason_codes,
        "reason_code": reason_codes[0] if reason_codes else None,
        "reason_codes": reason_codes,
        "enabled": _bool(payload.get("enabled")),
        "runner_enabled": _bool(payload.get("runner_enabled")),
        "runner_offline": _bool(payload.get("runner_offline")),
        "auth": {
            "status": auth.get("status") if auth.get("status") in {"connected", "degraded"} else None,
            "reason_code": _reason(auth.get("reason_code")),
        },
        "sources": {
            "total": _int(sources.get("total")),
            "enabled": _int(sources.get("enabled")),
            "degraded": _int(sources.get("degraded")),
            "next_due_at": _timestamp(sources.get("next_due_at")),
        },
        "queue": {
            "depth": _int(queue.get("depth")),
            "pending": _int(queue.get("pending")),
            "in_progress": _int(queue.get("in_progress")),
            "dead_letters": _int(queue.get("dead_letters")),
        },
        "quota": {
            "spent_today": _int(quota.get("spent_today")),
            "budget": _int(quota.get("budget")),
            "remaining": _int(quota.get("remaining")),
            "exhausted": _bool(quota.get("exhausted")),
            "available": _bool(quota.get("available")),
        },
        "last_tick_at": _timestamp(payload.get("last_tick_at")),
        "last_success_at": _timestamp(payload.get("last_success_at")),
        "staleness_seconds": _int(payload.get("staleness_seconds")),
        "suggested_actions": suggested,
    }


def is_success(view: Mapping[str, Any]) -> bool:
    if view["status"] == "connected":
        return view["ok"] is True
    return (
        view["status"] == "paused"
        and view["reason_codes"] == ["paused"]
        and view["auth"]["status"] == "connected"
    )


def _dash(value: Any) -> str:
    return "-" if value is None else str(value)


def _format(view: Mapping[str, Any]) -> str:
    sources, queue, quota = view["sources"], view["queue"], view["quota"]
    quota_text = (
        f"{_dash(quota['spent_today'])}/{_dash(quota['budget'])}"
        + (" exhausted" if quota["exhausted"] else "")
        if quota["available"]
        else "unavailable"
    )
    lines = [
        f"YouTube sync: {view['status']}"
        + (f" ({', '.join(view['reason_codes'])})" if view["reason_codes"] else ""),
        f"  auth: {_dash(view['auth']['status'])}",
        f"  sources: {_dash(sources['enabled'])}/{_dash(sources['total'])} enabled, "
        f"{_dash(sources['degraded'])} degraded, next due {_dash(sources['next_due_at'])}",
        f"  queue: depth {_dash(queue['depth'])}, dead letters {_dash(queue['dead_letters'])}",
        f"  quota: {quota_text}",
        f"  last tick: {_dash(view['last_tick_at'])}, last success: {_dash(view['last_success_at'])}",
    ]
    lines.extend(f"  next step: {action['command_hint']}" for action in view["suggested_actions"])
    return "\n".join(lines)


@contextmanager
def _logging_off() -> Iterator[None]:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(previous)


@click.group(name="youtube-sync", help="Inspect YouTube source sync.")
def youtube_sync() -> None:
    ...


@youtube_sync.command(name="status", help="Show YouTube sync status (read-only).")
@click.option("--json", "as_json", is_flag=True, help="Emit a JSON object.")
def status(as_json: bool) -> None:
    from app.knowledge_acquisition.sync_observability import read_youtube_sync_status
    from app.ops.host_secret_bootstrap import load_runtime_secret_values

    with _logging_off():
        view = project_status(read_youtube_sync_status(runtime_secret_lookup=load_runtime_secret_values))
    click.echo(json.dumps(view, sort_keys=True) if as_json else _format(view))
    if not is_success(view):
        raise SystemExit(1)
