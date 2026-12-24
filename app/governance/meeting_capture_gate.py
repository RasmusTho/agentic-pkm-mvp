"""Meeting capture start gate (MCA-S2, #6702).

Desktop meeting capture may start only when all of these hold:

- the user explicitly started it;
- the participant notice was shown and acknowledged, bound to the exact
  notice text by its SHA-256 (a stale or altered notice does not count);
- every configured remote provider's disclosure was acknowledged. v1 is
  local-only (owner decision D2), so ``configured_remote_providers()`` returns
  nothing and this branch is unreachable by default.

The notice text is owner-approved (D3) and must not be reworded here.
This module is a pure policy check; the production start command
(``app.heimdal.desktop_capture_start``) calls it before any session opens.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Literal

NoticeLanguage = Literal["sv", "en"]

# Owner-approved participant notice (D3, 2026-12-03). Do not reword.
NOTICE_TEXT: dict[str, str] = {
    "sv": (
        "Det här mötet spelas in och transkriberas lokalt på min dator för att skapa anteckningar. "
        "Inget skickas till externa tjänster. Jag ansvarar för att deltagarna har informerats."
    ),
    "en": (
        "This meeting is recorded and transcribed locally on my computer to create notes. "
        "Nothing is sent to external services. I am responsible for having informed the participants."
    ),
}
NOTICE_VERSION = "d3-2026-12-03"


def notice_sha256(language: NoticeLanguage) -> str:
    """The identity a client acknowledges: the hash of the exact notice text shown."""
    return hashlib.sha256(NOTICE_TEXT[language].encode("utf-8")).hexdigest()


def configured_remote_providers() -> tuple[str, ...]:
    """Remote providers configured for meeting assistance. v1 is local-only (D2)."""
    return ()


@dataclass(frozen=True)
class CaptureStartRequest:
    session_id: str
    device_id: str
    explicit_user_start: bool
    notice_language: NoticeLanguage
    acknowledged_notice_sha256: str | None
    acknowledged_provider_disclosures: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    refusals: tuple[str, ...]
    notice_version: str
    notice_language: str
    notice_sha256: str | None
    remote_providers: tuple[str, ...]


def evaluate_capture_start(
    request: CaptureStartRequest, *, remote_providers: tuple[str, ...]
) -> GateDecision:
    """Decide whether capture may start. Every unmet condition is listed."""
    refusals: list[str] = []
    if request.explicit_user_start is not True:
        refusals.append("explicit_user_start_missing")
    expected: str | None = None
    if request.notice_language not in NOTICE_TEXT:
        refusals.append("notice_language_unsupported")
    else:
        expected = notice_sha256(request.notice_language)
        if not request.acknowledged_notice_sha256:
            refusals.append("notice_not_acknowledged")
        elif request.acknowledged_notice_sha256 != expected:
            refusals.append("notice_acknowledgement_mismatch")
    for provider in sorted(set(remote_providers)):
        if provider not in request.acknowledged_provider_disclosures:
            refusals.append(f"provider_disclosure_missing:{provider}")
    return GateDecision(
        allowed=not refusals,
        refusals=tuple(refusals),
        notice_version=NOTICE_VERSION,
        notice_language=str(request.notice_language),
        notice_sha256=expected,
        remote_providers=tuple(sorted(set(remote_providers))),
    )


__all__ = [
    "NOTICE_TEXT",
    "NOTICE_VERSION",
    "CaptureStartRequest",
    "GateDecision",
    "configured_remote_providers",
    "evaluate_capture_start",
    "notice_sha256",
]
