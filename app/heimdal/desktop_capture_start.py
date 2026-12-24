"""Production start command for desktop meeting capture (MCA-S2 seam, #6702).

The only way to open a desktop meeting session for capture. In order:

1. evaluate the capture start gate (``app.governance.meeting_capture_gate``);
   a refusal raises ``CaptureStartRefused`` before anything is written;
2. durably append the acknowledgement receipt for the session
   (receipt before start);
3. open the desktop session in the shared meeting ledger.

The desktop audio adapter (S3, #6705) calls ``start_desktop_meeting_capture``
and must not open a desktop session any other way.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.governance.meeting_capture_gate import (
    CaptureStartRequest,
    GateDecision,
    configured_remote_providers,
    evaluate_capture_start,
)
from app.heimdal import meeting_ledger
from app.receipts.meeting_consent_receipts import (
    MeetingConsentReceipt,
    append_meeting_consent_receipt,
    utcnow,
)


class CaptureStartRefused(PermissionError):
    """Capture may not start; ``decision.refusals`` lists every unmet condition."""

    def __init__(self, decision: GateDecision) -> None:
        super().__init__("meeting capture start refused: " + ", ".join(decision.refusals))
        self.decision = decision


@dataclass(frozen=True)
class CaptureStartResult:
    session: meeting_ledger.MeetingSession
    session_created: bool
    receipt: dict[str, Any]
    receipt_created: bool


def start_desktop_meeting_capture(
    request: CaptureStartRequest,
    *,
    template_selection: dict[str, Any] | None = None,
    trace_id: str = "",
    vault_root: Path | None = None,
) -> CaptureStartResult:
    decision = evaluate_capture_start(request, remote_providers=configured_remote_providers())
    if not decision.allowed or decision.notice_sha256 is None:
        raise CaptureStartRefused(decision)
    receipt, receipt_created = append_meeting_consent_receipt(
        MeetingConsentReceipt(
            session_id=request.session_id,
            device_id=request.device_id,
            notice_version=decision.notice_version,
            notice_language=decision.notice_language,
            notice_sha256=decision.notice_sha256,
            remote_providers=list(decision.remote_providers),
            acknowledged_provider_disclosures=sorted(request.acknowledged_provider_disclosures),
            acknowledged_at=utcnow(),
        ),
        vault_root=vault_root,
    )
    session, session_created = meeting_ledger.open_meeting_session(
        session_id=request.session_id,
        device_id=request.device_id,
        template_selection=template_selection,
        trace_id=trace_id,
        ingress_source=meeting_ledger.SOURCE_DESKTOP,
    )
    return CaptureStartResult(session, session_created, receipt, receipt_created)


__all__ = ["CaptureStartRefused", "CaptureStartResult", "start_desktop_meeting_capture"]
