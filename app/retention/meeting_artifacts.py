"""Meeting artifact retention assessment (MCA-S11, issue #6711).

Implements ``docs/MEETING_CONTEXT_ASSISTANCE/ASSESS_MEETING_ARTIFACT_RETENTION.md``. This module is
not a retention capability and has no timer: it feeds meeting artifacts into the shared
``artifact_retention_assessment`` capability (:mod:`app.retention.assessor`) and the shared
candidate/hold ledger (:mod:`app.retention.candidates`), as
``docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership`` requires.

What it adds on top of the shared capability:

- **One assessment per artifact class.** Raw audio, transcript, notes, context bundle and session
  state of one meeting are separate artifacts. Each gets its own assessor call and its own ledger
  record; one class never inherits another's band, confidence or candidacy.
- **Open sessions are never candidates.** The ledger built here carries an
  ``ineligible_while_open`` predicate: a meeting artifact is ineligible until its session is
  closed in the CDLM session ledger *and* has a finalization receipt. Any lookup failure keeps the
  artifact ineligible (fail closed), because a wrongly open-looking session only delays a mark,
  while a wrongly finalized-looking one would expose a live meeting.

Owner decision D5 binds: assess and mark only. Nothing here deletes, moves or archives anything,
and a candidate mark is information only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.retention.assessor import (
    ArtifactRef,
    AssessmentRequest,
    EvidenceItem,
    LocalModelBinding,
    assess_artifact,
)
from app.retention.candidates import AssessmentEntry, RetentionLedger
from app.retention.policy_profile import RetentionPolicyProfile

#: The meeting artifact classes assessed separately (one record each).
MEETING_RAW_AUDIO = "meeting_raw_audio"
MEETING_TRANSCRIPT = "meeting_transcript"
MEETING_NOTES = "meeting_notes"
MEETING_CONTEXT_BUNDLE = "meeting_context_bundle"
MEETING_SESSION_STATE = "meeting_session_state"

MEETING_ARTIFACT_CLASSES: tuple[str, ...] = (
    MEETING_RAW_AUDIO,
    MEETING_TRANSCRIPT,
    MEETING_NOTES,
    MEETING_CONTEXT_BUNDLE,
    MEETING_SESSION_STATE,
)

_ID_PREFIX = "meeting/"

#: Answers whether a meeting session is finalized (closed and receipted).
SessionFinalized = Callable[[str], bool]

logger = logging.getLogger(__name__)


class UnknownMeetingArtifactClassError(ValueError):
    """The artifact class is not one of :data:`MEETING_ARTIFACT_CLASSES`."""


def meeting_artifact_id(session_id: str, artifact_class: str) -> str:
    """Stable artifact id of one meeting artifact class: ``meeting/<class>/<session_id>``."""
    if artifact_class not in MEETING_ARTIFACT_CLASSES:
        raise UnknownMeetingArtifactClassError(artifact_class)
    session = (session_id or "").strip()
    if not session:
        raise ValueError("session_id must be a non-empty string")
    return f"{_ID_PREFIX}{artifact_class}/{session}"


def parse_meeting_artifact_id(artifact_id: str) -> tuple[str, str] | None:
    """Return ``(session_id, artifact_class)`` for a meeting artifact id, else ``None``."""
    if not artifact_id.startswith(_ID_PREFIX):
        return None
    artifact_class, sep, session_id = artifact_id[len(_ID_PREFIX) :].partition("/")
    if not sep or artifact_class not in MEETING_ARTIFACT_CLASSES or not session_id:
        return None
    return session_id, artifact_class


@dataclass(frozen=True)
class MeetingArtifact:
    """One meeting artifact version to assess, with its own bounded evidence."""

    session_id: str
    artifact_class: str
    version: str
    evidence: Sequence[EvidenceItem]

    def artifact_ref(self) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=meeting_artifact_id(self.session_id, self.artifact_class),
            version=self.version,
        )


def session_is_finalized(
    session_id: str,
    *,
    session_lookup: Callable[[str], Any] | None = None,
    receipt_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
) -> bool:
    """True only when the session is closed in the ledger and has a finalization receipt.

    Production defaults read the CDLM session ledger (:mod:`app.heimdal.meeting_ledger`) and the
    finalization receipts (:mod:`app.heimdal.meeting_finalization`). Any failure answers ``False``.
    """
    try:
        if session_lookup is None:
            from app.heimdal.meeting_ledger import get_meeting_session

            session_lookup = get_meeting_session
        if receipt_lookup is None:
            from app.heimdal.meeting_finalization import latest_receipt

            receipt_lookup = latest_receipt
        session = session_lookup(session_id)
        if session is None or not getattr(session, "closed", False):
            return False
        return receipt_lookup(session_id) is not None
    except Exception:  # noqa: BLE001 - any lookup failure keeps the artifact ineligible.
        logger.warning(
            "meeting_retention_session_state_unavailable", extra={"reason": "lookup_failed"}
        )
        return False


def meeting_ineligible_while_open(
    session_finalized: SessionFinalized = session_is_finalized,
) -> Callable[[ArtifactRef], bool]:
    """Ledger predicate: a meeting artifact is ineligible until its session is finalized.

    Non-meeting artifact ids are not this predicate's concern and answer ``False``.
    """

    def _ineligible(artifact_ref: ArtifactRef) -> bool:
        parsed = parse_meeting_artifact_id(artifact_ref.artifact_id)
        if parsed is None:
            return False
        session_id, _artifact_class = parsed
        return not session_finalized(session_id)

    return _ineligible


def meeting_retention_ledger(
    path: Path | str,
    *,
    profile: RetentionPolicyProfile | None = None,
    clock: Callable[[], datetime] | None = None,
    session_finalized: SessionFinalized = session_is_finalized,
) -> RetentionLedger:
    """The shared retention ledger, with meeting artifacts ineligible while their session is open."""
    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["clock"] = clock
    return RetentionLedger(
        path,
        profile=profile,
        ineligible_while_open=meeting_ineligible_while_open(session_finalized),
        **kwargs,
    )


def assess_meeting_artifacts(
    artifacts: Sequence[MeetingArtifact],
    *,
    ledger: RetentionLedger,
    trace_id: str,
    local_model: LocalModelBinding | None = None,
    profile: RetentionPolicyProfile | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[AssessmentEntry]:
    """Assess each meeting artifact on its own and record one assessment record per artifact.

    Every artifact goes through the shared assessor separately with only its own evidence, so a
    good transcript can lower the value of raw audio only through evidence the caller put in the
    audio's own bundle. Returns the recorded ledger entries in input order. Marks nothing and
    deletes nothing: candidacy stays a derived, read-only status of the ledger.
    """
    if profile is None:
        profile = ledger.profile
    seen: set[tuple[str, str]] = set()
    for artifact in artifacts:
        if artifact.artifact_class not in MEETING_ARTIFACT_CLASSES:
            raise UnknownMeetingArtifactClassError(artifact.artifact_class)
        key = (artifact.session_id.strip(), artifact.artifact_class)
        if key in seen:
            raise ValueError("each meeting artifact class is assessed once per call")
        seen.add(key)

    entries: list[AssessmentEntry] = []
    for artifact in artifacts:
        request = AssessmentRequest(
            artifact_ref=artifact.artifact_ref(),
            artifact_class=artifact.artifact_class,
            evidence_bundle=tuple(artifact.evidence),
            profile_version=profile.version,
            trace_id=trace_id,
        )
        clock_kwargs = {"clock": clock} if clock is not None else {}
        record = assess_artifact(request, local_model=local_model, profile=profile, **clock_kwargs)
        entries.append(ledger.record_assessment(record, artifact_class=artifact.artifact_class))
    return entries


__all__ = [
    "MEETING_ARTIFACT_CLASSES",
    "MEETING_CONTEXT_BUNDLE",
    "MEETING_NOTES",
    "MEETING_RAW_AUDIO",
    "MEETING_SESSION_STATE",
    "MEETING_TRANSCRIPT",
    "MeetingArtifact",
    "UnknownMeetingArtifactClassError",
    "assess_meeting_artifacts",
    "meeting_artifact_id",
    "meeting_ineligible_while_open",
    "meeting_retention_ledger",
    "parse_meeting_artifact_id",
    "session_is_finalized",
]
