"""Append-only, WriteGuard-gated meeting capture acknowledgement receipts (#6702).

One receipt per meeting session records that the participant notice (and any
remote provider disclosure) was acknowledged before capture started. Receipts
live in the selected vault at
``<system_dir>/receipts/meeting_capture_consent/meeting_capture_consent-YYYYMM.jsonl``,
following ``app.receipts.revisit_dismissal_log``: dated append-only shards,
an exclusive append lock, and idempotency by ``session_id`` (a replay returns
the stored receipt and never writes a second one).

Durability: the appended line is flushed and fsynced, and a newly created shard
also fsyncs its directory entry, before the append returns, so capture can never
start ahead of its acknowledgement on disk. A replay whose identity fields
(device, notice version/language/hash, provider disclosures) differ from the
stored receipt is refused with :class:`MeetingConsentReceiptConflictError`: one
session's receipt never authorizes a different device or notice.
"""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config.paths import resolve_optional_vault_root
from app.vault.paths import NoVaultSelectedError, resolve_vault_system_dir_rel_or_default
from app.write_guard import DEFAULT_WRITE_GUARD

SCHEMA_VERSION = 1
MEETING_CONSENT_WRITE_ACTION = "meeting.capture_consent"
_SUBDIR = Path("receipts") / "meeting_capture_consent"
_SHARD_PREFIX = "meeting_capture_consent-"
_APPEND_LOCK_NAME = ".append.lock"


class MeetingConsentReceipt(BaseModel):
    schema_version: int = SCHEMA_VERSION
    session_id: str = Field(min_length=1)
    device_id: str = Field(min_length=1)
    notice_version: str
    notice_language: str
    notice_sha256: str = Field(min_length=64, max_length=64)
    remote_providers: list[str] = Field(default_factory=list)
    acknowledged_provider_disclosures: list[str] = Field(default_factory=list)
    acknowledged_at: datetime


class MeetingConsentReceiptWriteError(RuntimeError):
    """Raised when a receipt cannot be durably appended."""


class MeetingConsentReceiptConflictError(ValueError):
    """A replay for a session carries identity fields that differ from its stored receipt."""


#: Fields that identify what a session's acknowledgement authorizes. A replay must match them.
_IDENTITY_FIELDS = (
    "device_id",
    "notice_version",
    "notice_language",
    "notice_sha256",
    "remote_providers",
    "acknowledged_provider_disclosures",
)


def _identity(record: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        sorted(record.get(name) or []) if isinstance(record.get(name), list) else record.get(name)
        for name in _IDENTITY_FIELDS
    )


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def meeting_consent_dir(vault_root: Path | None = None) -> Path:
    root = vault_root if vault_root is not None else resolve_optional_vault_root()
    if root is None:
        raise NoVaultSelectedError("meeting consent receipts require a selected vault; VAULT_ROOT is unset")
    root = root.expanduser()
    return root / resolve_vault_system_dir_rel_or_default(root) / _SUBDIR


def iter_meeting_consent_receipts(vault_root: Path | None = None) -> list[dict[str, Any]]:
    try:
        directory = meeting_consent_dir(vault_root)
    except NoVaultSelectedError:
        return []
    if not directory.exists():
        return []
    records: list[dict[str, Any]] = []
    for shard in sorted(directory.glob(f"{_SHARD_PREFIX}*.jsonl")):
        for line in shard.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
    records.sort(key=lambda record: str(record.get("acknowledged_at") or ""))
    return records


def get_meeting_consent_receipt(session_id: str, vault_root: Path | None = None) -> dict[str, Any] | None:
    return next(
        (r for r in iter_meeting_consent_receipts(vault_root) if r.get("session_id") == session_id),
        None,
    )


def append_meeting_consent_receipt(
    receipt: MeetingConsentReceipt, *, vault_root: Path | None = None
) -> tuple[dict[str, Any], bool]:
    """Durably append one receipt; returns ``(stored, created)``."""
    # The only production write seam for these receipts: guard before any I/O.
    DEFAULT_WRITE_GUARD.assert_writes_allowed(MEETING_CONSENT_WRITE_ACTION)
    payload = receipt.model_dump(mode="json")
    try:
        directory = meeting_consent_dir(vault_root)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / _APPEND_LOCK_NAME).open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            existing = get_meeting_consent_receipt(receipt.session_id, vault_root)
            if existing is not None:
                if _identity(existing) != _identity(payload):
                    raise MeetingConsentReceiptConflictError(
                        f"session_id={receipt.session_id} already has an acknowledgement receipt "
                        "with different identity fields"
                    )
                return existing, False
            shard = directory / f"{_SHARD_PREFIX}{receipt.acknowledged_at.astimezone(timezone.utc).strftime('%Y%m')}.jsonl"
            created_shard = not shard.exists()
            with shard.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if created_shard:
                _fsync_dir(directory)
    except OSError as exc:
        raise MeetingConsentReceiptWriteError(
            f"meeting consent receipt append failed for session_id={receipt.session_id}: {exc}"
        ) from exc
    return payload, True


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


__all__ = [
    "MEETING_CONSENT_WRITE_ACTION",
    "MeetingConsentReceipt",
    "MeetingConsentReceiptConflictError",
    "MeetingConsentReceiptWriteError",
    "append_meeting_consent_receipt",
    "get_meeting_consent_receipt",
    "iter_meeting_consent_receipts",
    "meeting_consent_dir",
]
