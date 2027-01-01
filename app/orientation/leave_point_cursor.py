from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from uuid import uuid4

import yaml

from app.text.helpers import content_hash as _content_hash
from app.text.helpers import extract_title as _extract_title
from app.text.helpers import split_frontmatter as _split_frontmatter
from app.vault.manager import iter_vault_markdown_files

LEAVE_POINT_EVENT_TYPE = "workspace.leave_point.captured.v1"
LEAVE_POINT_CURSOR_VERSION = 1
DEFAULT_TTL = timedelta(hours=72)
MAX_TTL = timedelta(days=7)

ALLOWED_SOURCE_KINDS = {"artifact_activation", "canvas_session", "session_end"}
ALLOWED_CAPTURE_REASONS = {"artifact_focus", "artifact_interaction", "session_end"}
ALLOWED_CURSOR_FIELDS = {
    "cursor_version",
    "event_type",
    "vault_id",
    "channel",
    "artifact_uuid",
    "captured_at",
    "expires_at",
    "last_session_id",
    "trace_id",
    "source_ref",
    "content_hash_at_capture",
    "capture_reason",
    "vault_binding_id",
}
ALLOWED_SOURCE_REF_FIELDS = {"kind", "ref_id"}


@dataclass(frozen=True)
class LeavePointArtifactRef:
    artifact_uuid: str | None
    logical_ref: str | None
    title: str | None


@dataclass(frozen=True)
class LeavePointSourceRef:
    kind: str | None
    trace_id: str | None


@dataclass(frozen=True)
class LeavePointProjection:
    status: Literal["absent", "present", "stale", "artifact_missing", "degraded"]
    artifact_ref: LeavePointArtifactRef
    captured_at: str | None
    last_session_id: str | None
    authority_role: Literal["operational_trace_pointer", "derived_runtime_projection"]
    source_ref: LeavePointSourceRef


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _db_path() -> Path:
    configured = os.getenv("LEAVE_POINT_TRACE_DB")
    if configured:
        return Path(configured).expanduser()
    return Path(os.getenv("RUNTIME_TRACE_DIR", "runtime/orientation")).expanduser() / "leave_point_trace.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS leave_point_trace_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            vault_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            artifact_uuid TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            payload TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_leave_point_trace_scope
        ON leave_point_trace_events(vault_id, channel, captured_at, id)
        """
    )
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(leave_point_trace_events)")}
    if "vault_binding_id" not in columns:
        # MVR-05B4c4: rows captured before binding keying stay NULL (legacy-only).
        conn.execute("ALTER TABLE leave_point_trace_events ADD COLUMN vault_binding_id TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_leave_point_trace_binding_scope
        ON leave_point_trace_events(vault_binding_id, channel, captured_at, id)
        """
    )
    conn.commit()
    return conn


def _binding_rows(vault_binding_id: str, channel: str) -> list[sqlite3.Row]:
    """A scoped read: open the cursor DB read-only and never create or migrate it.

    An absent DB, or one written before binding keying, is an empty projection.
    """

    path = _db_path()
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            """
            SELECT payload
            FROM leave_point_trace_events
            WHERE vault_binding_id = ? AND channel = ?
            ORDER BY captured_at DESC, id DESC
            LIMIT 50
            """,
            (vault_binding_id, channel),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _safe_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _safe_ref_id(value: str) -> str:
    candidate = PurePosixPath(value)
    if not value or value.startswith("/") or ".." in candidate.parts:
        raise ValueError("source_ref.ref_id must not be an absolute or escaping path")
    return candidate.as_posix()


def _frontmatter(body: str) -> dict[str, Any]:
    frontmatter, _ = _split_frontmatter(body)
    if frontmatter is None:
        return {}
    try:
        parsed = yaml.safe_load(frontmatter) or {}
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _artifact_metadata(path: Path, vault_root: Path) -> tuple[str | None, str, str, str]:
    body = path.read_text(encoding="utf-8")
    frontmatter = _frontmatter(body)
    artifact_uuid = _safe_str(frontmatter.get("uuid") or frontmatter.get("id"))
    logical_ref = path.relative_to(vault_root).as_posix()
    title = _extract_title(body, fallback=path.stem)
    return artifact_uuid, logical_ref, title, _content_hash(body)


def find_artifact_by_uuid(vault_root: Path, artifact_uuid: str) -> tuple[str, str, str] | None:
    if not vault_root.exists():
        return None
    for path in iter_vault_markdown_files(vault_root):
        if not path.is_file():
            continue
        try:
            resolved_uuid, logical_ref, title, content_hash = _artifact_metadata(path, vault_root)
        except Exception:
            continue
        if resolved_uuid == artifact_uuid:
            return logical_ref, title, content_hash
    return None


def capture_leave_point_cursor(
    *,
    vault_id: str,
    channel: str,
    artifact_uuid: str,
    source_kind: Literal["artifact_activation", "canvas_session", "session_end"],
    source_ref_id: str,
    capture_reason: Literal["artifact_focus", "artifact_interaction", "session_end"],
    last_session_id: str | None = None,
    trace_id: str | None = None,
    content_hash_at_capture: str | None = None,
    captured_at: datetime | None = None,
    ttl: timedelta = DEFAULT_TTL,
    vault_binding_id: str | None = None,
) -> dict[str, Any]:
    """Append one cursor event; ``vault_binding_id`` keys it to the producing binding.

    An unstamped event (no proven binding) is visible only to the carrier-free,
    display-name keyed read.
    """
    if source_kind not in ALLOWED_SOURCE_KINDS:
        raise ValueError("invalid leave-point source kind")
    if capture_reason not in ALLOWED_CAPTURE_REASONS:
        raise ValueError("invalid leave-point capture reason")
    artifact_uuid = _safe_str(artifact_uuid) or ""
    vault_id = _safe_str(vault_id) or ""
    channel = _safe_str(channel) or ""
    resolved_trace_id = _safe_str(trace_id) or uuid4().hex
    if not artifact_uuid or not vault_id or not channel or not resolved_trace_id:
        raise ValueError("vault_id, channel, artifact_uuid, and trace_id are required")
    if ttl <= timedelta(0) or ttl > MAX_TTL:
        raise ValueError("leave-point cursor TTL must be positive and at most 7 days")

    captured = captured_at or _now()
    event = {
        "cursor_version": LEAVE_POINT_CURSOR_VERSION,
        "event_type": LEAVE_POINT_EVENT_TYPE,
        "vault_id": vault_id,
        "channel": channel,
        "artifact_uuid": artifact_uuid,
        "captured_at": _iso(captured),
        "expires_at": _iso(captured + ttl),
        "last_session_id": _safe_str(last_session_id),
        "trace_id": resolved_trace_id,
        "source_ref": {
            "kind": source_kind,
            "ref_id": _safe_ref_id(source_ref_id),
        },
        "content_hash_at_capture": _safe_str(content_hash_at_capture),
        "capture_reason": capture_reason,
    }
    binding_id = _safe_str(vault_binding_id)
    if binding_id is not None:
        event["vault_binding_id"] = binding_id
    with _connect() as conn:
        # Past the hard maximum lifetime a row can never be read again (ADR-0008).
        conn.execute(
            "DELETE FROM leave_point_trace_events WHERE captured_at < ?",
            (_iso(_now() - MAX_TTL),),
        )
        conn.execute(
            """
            INSERT INTO leave_point_trace_events (
                event_type, vault_id, channel, artifact_uuid, captured_at, trace_id, payload,
                vault_binding_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                LEAVE_POINT_EVENT_TYPE,
                vault_id,
                channel,
                artifact_uuid,
                event["captured_at"],
                resolved_trace_id,
                json.dumps(event, sort_keys=True, separators=(",", ":")),
                binding_id,
            ),
        )
        conn.commit()
    return event


def capture_note_leave_point(
    *,
    note_path: Path,
    vault_root: Path,
    vault_id: str,
    channel: str,
    capture_reason: Literal["artifact_focus", "artifact_interaction"],
    vault_binding_id: str | None = None,
) -> bool:
    """Make a note the leave point, if the projection can find that note again.

    The identity and hash come from the same reader as the projection, so a
    fresh capture is never projected as missing or stale.
    """
    artifact_uuid, logical_ref, _, content_hash = _artifact_metadata(
        note_path.resolve(), vault_root.resolve()
    )
    if artifact_uuid is None:
        return False
    capture_leave_point_cursor(
        vault_id=vault_id,
        channel=channel,
        artifact_uuid=artifact_uuid,
        source_kind="artifact_activation",
        source_ref_id=logical_ref,
        capture_reason=capture_reason,
        content_hash_at_capture=content_hash,
        vault_binding_id=vault_binding_id,
    )
    return True


def _valid_cursor_event(
    payload: Any,
    *,
    vault_id: str | None,
    channel: str,
    now: datetime,
    vault_binding_id: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if set(payload) - ALLOWED_CURSOR_FIELDS:
        return None
    source_ref = payload.get("source_ref")
    if not isinstance(source_ref, dict) or set(source_ref) - ALLOWED_SOURCE_REF_FIELDS:
        return None
    if payload.get("cursor_version") != LEAVE_POINT_CURSOR_VERSION:
        return None
    if payload.get("event_type") != LEAVE_POINT_EVENT_TYPE:
        return None
    if payload.get("channel") != channel:
        return None
    if vault_binding_id is not None:
        if payload.get("vault_binding_id") != vault_binding_id:
            return None
    elif payload.get("vault_id") != vault_id:
        return None
    if not _safe_str(payload.get("artifact_uuid")) or not _safe_str(payload.get("trace_id")):
        return None
    if source_ref.get("kind") not in ALLOWED_SOURCE_KINDS or not _safe_str(source_ref.get("ref_id")):
        return None
    if payload.get("capture_reason") not in ALLOWED_CAPTURE_REASONS:
        return None
    captured_at = _parse_iso(payload.get("captured_at"))
    expires_at = _parse_iso(payload.get("expires_at"))
    if captured_at is None or expires_at is None or expires_at <= now:
        return None
    if expires_at - captured_at > MAX_TTL:
        return None
    return payload


def _projection(
    *,
    status: Literal["absent", "present", "stale", "artifact_missing", "degraded"],
    artifact_uuid: str | None = None,
    logical_ref: str | None = None,
    title: str | None = None,
    captured_at: str | None = None,
    last_session_id: str | None = None,
    authority_role: Literal["operational_trace_pointer", "derived_runtime_projection"],
    source_kind: str | None = None,
    trace_id: str | None = None,
) -> LeavePointProjection:
    return LeavePointProjection(
        status=status,
        artifact_ref=LeavePointArtifactRef(
            artifact_uuid=artifact_uuid,
            logical_ref=logical_ref,
            title=title,
        ),
        captured_at=captured_at,
        last_session_id=last_session_id,
        authority_role=authority_role,
        source_ref=LeavePointSourceRef(kind=source_kind, trace_id=trace_id),
    )


def _display_name_rows(vault_id: str, channel: str) -> list[sqlite3.Row]:
    try:
        with _connect() as conn:
            return conn.execute(
                """
                SELECT payload
                FROM leave_point_trace_events
                WHERE vault_id = ? AND channel = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 50
                """,
                (vault_id, channel),
            ).fetchall()
    except Exception:
        return []


def latest_leave_point_projection(
    *,
    vault_id: str,
    channel: str,
    vault_root: Path,
    derived_label: str | None = None,
    derived_at: str | None = None,
    vault_binding_id: str | None = None,
) -> LeavePointProjection:
    """Latest valid cursor for the carrier-free display-name key, or one binding.

    With ``vault_binding_id`` (a scoped read, MVR-05B4c4) the cursor is keyed by
    binding, so two bindings sharing a display name keep separate cursors, and the
    DB is opened read-only: the read never creates, migrates or writes it.
    """

    if vault_binding_id is not None:
        rows = _binding_rows(vault_binding_id, channel)
    else:
        rows = _display_name_rows(vault_id, channel)
    now = _now()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        event = _valid_cursor_event(
            payload,
            vault_id=vault_id,
            channel=channel,
            now=now,
            vault_binding_id=vault_binding_id,
        )
        if event is None:
            continue
        artifact_uuid = str(event["artifact_uuid"])
        source_ref = event["source_ref"]
        artifact = find_artifact_by_uuid(vault_root, artifact_uuid)
        if artifact is None:
            return _projection(
                status="artifact_missing",
                artifact_uuid=artifact_uuid,
                captured_at=event["captured_at"],
                last_session_id=event.get("last_session_id"),
                authority_role="operational_trace_pointer",
                source_kind=source_ref.get("kind"),
                trace_id=event.get("trace_id"),
            )
        logical_ref, title, current_hash = artifact
        captured_hash = event.get("content_hash_at_capture")
        if captured_hash and captured_hash != current_hash:
            return _projection(
                status="stale",
                artifact_uuid=artifact_uuid,
                logical_ref=logical_ref,
                title=title,
                captured_at=event["captured_at"],
                last_session_id=event.get("last_session_id"),
                authority_role="operational_trace_pointer",
                source_kind=source_ref.get("kind"),
                trace_id=event.get("trace_id"),
            )
        return _projection(
            status="present",
            artifact_uuid=artifact_uuid,
            logical_ref=logical_ref,
            title=title,
            captured_at=event["captured_at"],
            last_session_id=event.get("last_session_id"),
            authority_role="operational_trace_pointer",
            source_kind=source_ref.get("kind"),
            trace_id=event.get("trace_id"),
        )

    return _projection(
        status="absent",
        title=derived_label,
        captured_at=derived_at,
        authority_role="derived_runtime_projection",
        source_kind=None,
        trace_id=None,
    )


def append_raw_leave_point_trace(payload: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO leave_point_trace_events (
                event_type, vault_id, channel, artifact_uuid, captured_at, trace_id, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("corrupt", "unknown", "unknown", "unknown", _iso(_now()), "corrupt", payload),
        )
        conn.commit()


def clear_leave_point_trace() -> None:
    path = _db_path()
    if path.exists():
        path.unlink()


__all__ = [
    "ALLOWED_CURSOR_FIELDS",
    "ALLOWED_SOURCE_REF_FIELDS",
    "DEFAULT_TTL",
    "LEAVE_POINT_EVENT_TYPE",
    "LeavePointProjection",
    "append_raw_leave_point_trace",
    "capture_leave_point_cursor",
    "capture_note_leave_point",
    "clear_leave_point_trace",
    "latest_leave_point_projection",
]
