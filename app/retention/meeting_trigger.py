"""Run the meeting retention assessment after a meeting is finalized (#6791).

:func:`app.heimdal.meeting_finalization.finalize_session` calls
:func:`schedule_meeting_retention` once the finalization is durable. The work runs on a daemon
thread, because a local model may need minutes: it never delays, fails or blocks finalization.

Each artifact class that exists for the finalized state is assessed on its own by
:func:`app.retention.meeting_artifacts.assess_meeting_artifacts`. The meeting's analysis note and
its context bundles have no stored artifact of a listed class and are not assessed.

There is no timer. When the triggering meeting could be assessed, meetings already in the ledger
whose latest assessment is due again (unavailable for a day, older than the review cadence, or
made under another profile version) are assessed too. ``retention assess-meeting`` runs the same
work by hand. While the local model is unavailable the first attempt stops the run, so the
append-only ledger does not grow with repeated failures.

Owner decisions: D2 local-only (the loopback-only assessor seam is used unchanged) and D5 assess
and mark only. Nothing here deletes or moves anything. Logs carry ids and outcomes only.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.retention.assessor import MAX_EXCERPT_CHARS, EvidenceItem, LocalModelBinding
from app.retention.candidates import AssessmentEntry, RetentionLedger
from app.retention.candidates_view import configured_ledger_path
from app.retention.meeting_artifacts import (
    MEETING_NOTES,
    MEETING_RAW_AUDIO,
    MEETING_SESSION_STATE,
    MEETING_TRANSCRIPT,
    MeetingArtifact,
    assess_meeting_artifacts,
    meeting_retention_ledger,
    parse_meeting_artifact_id,
)

#: How long an assessment that found no usable local model waits before it is tried again.
UNAVAILABLE_RETRY = timedelta(days=1)

logger = logging.getLogger(__name__)

#: One assessment run at a time per process, so two meetings never assess the same artifact twice.
_RUN_LOCK = threading.Lock()


def schedule_meeting_retention(
    session_id: str, receipt: Mapping[str, Any]
) -> threading.Thread | None:
    """Assess one finalized meeting in the background. Never raises; ``None`` when not configured."""
    try:
        if configured_ledger_path() is None:
            return None
        thread = threading.Thread(
            target=_run_isolated,
            args=(session_id, dict(receipt)),
            name=f"meeting-retention-{session_id}",
            daemon=True,
        )
        thread.start()
        return thread
    except Exception:  # noqa: BLE001 - retention must never affect finalization.
        logger.warning("meeting_retention_not_scheduled", exc_info=True)
        return None


def _run_isolated(session_id: str, receipt: Mapping[str, Any]) -> None:
    try:
        run_meeting_retention(session_id, receipt=receipt)
    except Exception as exc:  # noqa: BLE001 - background work; the type is enough to diagnose.
        logger.warning(
            "meeting_retention_failed session=%s error=%s", session_id, type(exc).__name__
        )


def run_meeting_retention(
    session_id: str,
    *,
    receipt: Mapping[str, Any] | None = None,
    local_model: LocalModelBinding | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[AssessmentEntry]:
    """Assess one finalized meeting where due, then other due meetings. Returns new entries."""
    path = configured_ledger_path()
    if path is None:
        return []
    now = clock or (lambda: datetime.now(UTC))
    with _RUN_LOCK:
        ledger = meeting_retention_ledger(path, clock=now)
        if receipt is None:
            receipt = _latest_receipt(session_id)
        entries = _assess_due(ledger, session_id, receipt, local_model, now)
        if not _model_answered(entries):
            return entries
        for other in _known_sessions(ledger):
            if other == session_id:
                continue
            added = _assess_due(ledger, other, _latest_receipt(other), local_model, now)
            entries.extend(added)
            if added and not _model_answered(added):
                break
        return entries


def _latest_receipt(session_id: str) -> Mapping[str, Any] | None:
    from app.heimdal.meeting_finalization import latest_receipt

    return latest_receipt(session_id)


def _model_answered(entries: list[AssessmentEntry]) -> bool:
    return bool(entries) and all(entry.assessment.outcome != "unavailable" for entry in entries)


def _known_sessions(ledger: RetentionLedger) -> list[str]:
    sessions: dict[str, None] = {}
    for entry in ledger.entries():
        if isinstance(entry, AssessmentEntry):
            parsed = parse_meeting_artifact_id(entry.artifact_ref.artifact_id)
            if parsed is not None:
                sessions[parsed[0]] = None
    return list(sessions)


def _assess_due(
    ledger: RetentionLedger,
    session_id: str,
    receipt: Mapping[str, Any] | None,
    local_model: LocalModelBinding | None,
    clock: Callable[[], datetime],
) -> list[AssessmentEntry]:
    if receipt is None:
        return []
    recorded = [entry for entry in ledger.entries() if isinstance(entry, AssessmentEntry)]
    now = clock().astimezone(UTC)
    due = [
        artifact
        for artifact in meeting_artifacts_for(session_id, receipt)
        if _is_due(ledger, artifact, recorded, now)
    ]
    entries: list[AssessmentEntry] = []
    for artifact in due:
        entries.extend(
            assess_meeting_artifacts(
                [artifact],
                ledger=ledger,
                trace_id=f"meeting-retention:{session_id}"[:128],
                local_model=local_model,
                clock=clock,
            )
        )
    logger.info("meeting_retention_assessed session=%s artifacts=%d", session_id, len(entries))
    return entries


def _is_due(
    ledger: RetentionLedger,
    artifact: MeetingArtifact,
    recorded: list[AssessmentEntry],
    now: datetime,
) -> bool:
    ref = artifact.artifact_ref()
    records = [entry.assessment for entry in recorded if entry.artifact_ref == ref]
    if not records:
        return True
    latest = max(records, key=lambda record: record.assessed_at)
    if latest.profile_version != ledger.profile.version:
        return True
    wait = (
        UNAVAILABLE_RETRY
        if latest.outcome == "unavailable"
        else timedelta(days=ledger.profile.review.cadence_days)
    )
    return now - latest.assessed_at.astimezone(UTC) >= wait


def meeting_artifacts_for(session_id: str, receipt: Mapping[str, Any]) -> list[MeetingArtifact]:
    """The meeting's existing artifacts in this finalization state, each with its own evidence."""
    from app.heimdal import meeting_blocks, meeting_finalization, meeting_ledger

    version = str(receipt["finalization_state"])
    refs = receipt.get("artifact_refs") or {}
    missing = len(receipt.get("missing_seqs") or [])
    quality = "complete" if receipt.get("completeness") == "complete" else f"{missing} gaps"
    segments = len(meeting_ledger.build_gap_report(session_id)["received"])
    vault_root = meeting_finalization.resolve_vault_root()
    transcript = _read_note(vault_root, refs.get("transcript"))

    def artifact(artifact_class: str, *evidence: EvidenceItem) -> MeetingArtifact:
        return MeetingArtifact(
            session_id=session_id,
            artifact_class=artifact_class,
            version=version,
            evidence=evidence,
        )

    found: list[MeetingArtifact] = []
    if segments:
        found.append(
            artifact(
                MEETING_RAW_AUDIO,
                _item("uniqueness_and_recoverability", "Unique recording; cannot be made again."),
                _item(
                    "transcript_quality_and_raw_audio_value",
                    f"Transcript of this audio: {quality}."
                    if transcript is not None
                    else "No transcript of this audio was found.",
                ),
                _item("relations_and_dependencies", f"{segments} recorded audio segments."),
            )
        )
    if transcript is not None:
        found.append(
            artifact(
                MEETING_TRANSCRIPT,
                _item(
                    "uniqueness_and_recoverability",
                    f"Derived by speech recognition from {segments} recorded audio segments.",
                ),
                _item("source_quality_and_verification_need", f"Transcript coverage: {quality}."),
                _item("file_size_and_available_storage", f"{len(transcript.encode())} bytes"),
                _excerpt(transcript),
            )
        )
    if any(
        block.block_type == meeting_blocks.TYPE_USER_NOTE and not block.retired
        for block in meeting_blocks.blocks_for_session(session_id)
    ):
        notes = _read_note(vault_root, refs.get("user_notes"))
        if notes is not None:
            found.append(
                artifact(
                    MEETING_NOTES,
                    _item("human_effort_and_development", "Written by the user in the meeting."),
                    _item("uniqueness_and_recoverability", "Unique; cannot be derived again."),
                    _excerpt(notes),
                )
            )
    found.append(
        artifact(
            MEETING_SESSION_STATE,
            _item(
                "relations_and_dependencies",
                f"Links {segments} audio segments to the meeting's transcript and receipts.",
            ),
            _item("source_quality_and_verification_need", f"Recorded coverage: {quality}."),
        )
    )
    return found


def _item(signal: str, value: str) -> EvidenceItem:
    return EvidenceItem(evidence_id=signal, signal=signal, value=value)


def _excerpt(body: str) -> EvidenceItem:
    return EvidenceItem(
        evidence_id="excerpt",
        signal="evergreen_or_long_term_retention",
        excerpt=body[:MAX_EXCERPT_CHARS],
    )


def _read_note(vault_root: Path | None, rel_path: str | None) -> str | None:
    """The body of one materialized meeting note without frontmatter, or ``None`` if absent."""
    if vault_root is None or not rel_path:
        return None
    root = vault_root.resolve()
    path = (root / rel_path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        _front, sep, body = text[4:].partition("\n---\n")
        if sep:
            text = body
    return text.strip()


__all__ = [
    "UNAVAILABLE_RETRY",
    "meeting_artifacts_for",
    "run_meeting_retention",
    "schedule_meeting_retention",
]
