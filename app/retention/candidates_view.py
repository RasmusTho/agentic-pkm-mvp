"""Read-only view of retention candidates (R0-5, #6718).

Implements ``docs/SHARED_RETENTION_POLICY_PROFILE/SURFACE_RETENTION_CANDIDATES.md``: a list of the
artifact versions the ledger (:mod:`app.retention.candidates`) currently marks as candidates, each
with its class, band, confidence, rationale and the evidence ids the assessment relied on, so the
owner can judge assessment quality before deletion is ever enabled.

The view is information only (owner decisions D5 and option B). It reads the ledger and returns
rows; it offers no Keep, Hold, write or delete operation, and it shows no artifact content beyond
the rationale. Held, Keep-postponed, stale and otherwise non-candidate versions are absent because
the ledger's derived candidate status already excludes them.

The ledger location is :func:`configured_ledger_path` (#6791). The ledger is opened through
:func:`app.retention.meeting_artifacts.meeting_retention_ledger` (#6711), so a meeting artifact of
a session that is not yet finalized never appears as a candidate here. Without a location (no
:data:`RETENTION_LEDGER_PATH_ENV` and no instance registry) the view reports
``not_configured`` instead of an empty list. A corrupt ledger raises
:class:`~app.retention.candidates.RetentionLedgerCorruptError`; callers show it as unreadable,
never as "no candidates".
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.retention.candidates import (
    CandidateStatus,
    RetentionLedger,
    RetentionLedgerCorruptError,
)
from app.retention.meeting_artifacts import meeting_retention_ledger

__all__ = [
    "RETENTION_LEDGER_PATH_ENV",
    "RetentionCandidateRow",
    "RetentionCandidatesView",
    "RetentionLedgerCorruptError",
    "build_retention_candidates_view",
    "configured_ledger_path",
    "read_configured_retention_candidates_view",
]

#: Environment variable naming the retention ledger file the view reads.
RETENTION_LEDGER_PATH_ENV = "RETENTION_LEDGER_PATH"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetentionCandidateRow(_Frozen):
    """One candidate artifact version as shown in the list."""

    artifact_id: str
    version: str
    artifact_class: str | None
    band: str | None
    confidence: float | None
    rationale: str | None
    evidence_ids: tuple[str, ...]
    profile_version: int
    assessed_at: datetime | None


class RetentionCandidatesView(_Frozen):
    """The candidate list. ``read_only`` is always true: the view declares no actions."""

    state: Literal["ok", "not_configured"]
    read_only: Literal[True] = True
    candidates: tuple[RetentionCandidateRow, ...] = ()
    #: Artifact versions the local assessor could not judge yet. They are never candidates.
    unassessed: int = 0
    evaluated_at: datetime | None = None


def configured_ledger_path() -> Path | None:
    """The ledger path: the explicit one, else the durable instance state, else ``None``.

    The default sits beside the instance vault registry, on the volume that survives a redeploy.
    """
    raw = os.environ.get(RETENTION_LEDGER_PATH_ENV, "").strip()
    if raw:
        return Path(raw)
    registry = os.environ.get("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
    return Path(registry).parent / "retention" / "ledger.jsonl" if registry else None


def build_retention_candidates_view(ledger: RetentionLedger | None) -> RetentionCandidatesView:
    """Project the ledger's current candidates into read-only rows; ``None`` means not configured."""
    if ledger is None:
        return RetentionCandidatesView(state="not_configured")
    statuses = ledger.statuses()
    rows = tuple(_row(status) for status in statuses if status.is_candidate)
    unassessed = sum(status.reason == "outcome_not_assessed" for status in statuses)
    evaluated_at = statuses[0].evaluated_at if statuses else None
    return RetentionCandidatesView(
        state="ok", candidates=rows, unassessed=unassessed, evaluated_at=evaluated_at
    )


def read_configured_retention_candidates_view() -> RetentionCandidatesView:
    """The view over the configured ledger; ``not_configured`` when no location is set."""
    path = configured_ledger_path()
    return build_retention_candidates_view(
        meeting_retention_ledger(path) if path is not None else None
    )


def _row(status: CandidateStatus) -> RetentionCandidateRow:
    return RetentionCandidateRow(
        artifact_id=status.artifact_ref.artifact_id,
        version=status.artifact_ref.version,
        artifact_class=status.artifact_class,
        band=status.band,
        confidence=status.confidence,
        rationale=status.rationale,
        evidence_ids=status.evidence_ids,
        profile_version=status.profile_version,
        assessed_at=status.assessed_at,
    )
