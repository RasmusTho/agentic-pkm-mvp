"""One participant-notice acknowledgement per capture device (#6774).

Owner decision 2026-12-09 (feature #6772) replaces the per-meeting acknowledgement of #6699 D3:
the user acknowledges the owner-approved notice once on each device, and later starts from that
device need no form. The acknowledgement is an append-only grant in the Heimdal consent ledger,
scoped to the device and bound to the exact notice text by its SHA-256. A changed notice text has a
new hash, so the old acknowledgement no longer counts and the device must acknowledge again.

Every start still runs the S2 gate (``app.governance.meeting_capture_gate``) with the hash and
still writes its per-meeting consent receipt; this module only supplies the hash a device has
already acknowledged.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.governance.meeting_capture_gate import NOTICE_TEXT, NOTICE_VERSION, notice_sha256
from app.heimdal import consent_ledger

NOTICE_SCOPE_PREFIX = "meeting_notice:"


class NoticeAcknowledgementMismatch(ValueError):
    """The acknowledged hash is not the current notice text in that language."""


def notice_scope(device_id: str) -> str:
    return f"{NOTICE_SCOPE_PREFIX}{device_id}"


def _current_hash(language: str) -> str | None:
    if language not in NOTICE_TEXT:
        return None
    return notice_sha256(language)  # type: ignore[arg-type]


def current_notice_acknowledgement(device_id: str) -> dict[str, Any] | None:
    """The device's acknowledgement of the current notice text, or ``None``."""
    for grant in sorted(
        consent_ledger.list_active_grants(scope=notice_scope(device_id)),
        key=lambda row: row.sequence,
        reverse=True,
    ):
        language = str(grant.payload.get("notice_language") or "")
        sha = grant.payload.get("notice_sha256")
        if sha and sha == _current_hash(language):
            return {
                "device_id": device_id,
                "notice_language": language,
                "notice_sha256": sha,
                "notice_version": grant.payload.get("notice_version"),
                "grant_ref": grant.grant_ref,
                "acknowledged_at": grant.granted_at.isoformat(),
            }
    return None


def record_notice_acknowledgement(
    *, device_id: str, notice_language: str, notice_sha256: str, acknowledged_by: str = "owner"
) -> dict[str, Any]:
    """Record that the user acknowledged the current notice on ``device_id``.

    Idempotent for the same language and text; a stale or altered hash is refused.
    """
    device_id = device_id.strip()
    if not device_id:
        raise ValueError("device_id is required")
    expected = _current_hash(notice_language)
    if expected is None or notice_sha256 != expected:
        raise NoticeAcknowledgementMismatch(
            "The acknowledged notice does not match the current notice text."
        )
    existing = current_notice_acknowledgement(device_id)
    if existing is not None and existing["notice_language"] == notice_language:
        return existing
    consent_ledger.grant_consent(
        grant_ref=f"meeting-notice:{device_id}:{uuid.uuid4().hex[:12]}",
        basis="self_record",
        scope=notice_scope(device_id),
        granted_by=acknowledged_by,
        capture_profile={"modality": "meeting_audio"},
        payload={
            "notice_language": notice_language,
            "notice_sha256": notice_sha256,
            "notice_version": NOTICE_VERSION,
        },
    )
    acknowledgement = current_notice_acknowledgement(device_id)
    if acknowledgement is None:
        raise RuntimeError("the notice acknowledgement was not recorded")
    return acknowledgement


__all__ = [
    "NoticeAcknowledgementMismatch",
    "current_notice_acknowledgement",
    "notice_scope",
    "record_notice_acknowledgement",
]
