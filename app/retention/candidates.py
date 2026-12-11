"""Deterministic retention candidate status, holds and Keep postponement (R0-4, #6717).

Implements ``docs/SHARED_RETENTION_POLICY_PROFILE/RECORD_RETENTION_CANDIDATES_AND_HOLDS.md`` over
the read-only assessor (:mod:`app.retention.assessor`). This layer records assessments and the
human ``Hold``/``Keep`` controls, and derives candidate status from them. It never deletes, moves
or archives anything: a candidate mark is information only (owner decision D5, reclaim off).

Storage surface decision (``docs/SEPARATING_PERSISTENCE_SURFACES/README.md``): the ledger is a
**system-surface, durable** record. Hold, release and Keep are human authority actions that cannot
be re-derived, and an assessment from a local model is not reproducible byte-for-byte, so neither
is a rebuildable projection. Candidate status, in contrast, is never stored: it is recomputed on
every read from the records, the current policy profile and the clock, so it cannot go stale.

The ledger is one append-only JSON-lines file chosen by the caller. Records are never rewritten or
removed. A malformed or unreadable line fails closed with :class:`RetentionLedgerCorruptError`
instead of being skipped, because skipping a lost ``hold`` line could turn an artifact into a
candidate.

Candidate status holds only when all of these are true for the latest assessment of one artifact
version:

- the assessment is ``assessed``, its band is Low and its confidence is at least
  ``candidacy.min_confidence`` of the current profile;
- the assessment was made under the current profile version and is fresh (not older than
  ``assessment.max_age_days`` and not dated in the future);
- no ``Hold`` is in effect for the artifact (a hold wins over any model output, in any arrival
  order, until it is released);
- no ``Keep`` postponement is in effect, and after one ends only an assessment made at or after
  its end can mark a candidate (the item is assessed again);
- the artifact class contract does not exclude the class, and the caller's
  ineligible-while-open predicate (for example an open meeting session, supplied by #6711) does
  not apply.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.retention.assessor import ArtifactRef, RetentionAssessmentRecord
from app.retention.policy_profile import RetentionPolicyProfile, load_policy_profile

LEDGER_SCHEMA_VERSION = 1

ControlKind = Literal["hold", "release", "keep"]

CandidateReason = Literal[
    "candidate",
    "not_assessed",
    "outcome_not_assessed",
    "band_not_low",
    "below_min_confidence",
    "profile_version_mismatch",
    "stale_assessment",
    "assessment_in_future",
    "hold_in_effect",
    "keep_postponed",
    "keep_requires_reassessment",
    "class_excluded",
    "ineligible_while_open",
]

#: Predicate over an artifact class: ``True`` when its class contract excludes it from candidacy.
ClassExclusion = Callable[[str], bool]
#: Predicate over an artifact version: ``True`` while it is ineligible (for example open).
IneligibleWhileOpen = Callable[[ArtifactRef], bool]


class RetentionLedgerCorruptError(RuntimeError):
    """The ledger file has a malformed or unreadable record; candidacy is refused, not guessed."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AssessmentEntry(_Strict):
    """One stored assessment of one artifact version. Every assessment is its own record."""

    entry: Literal["assessment"] = "assessment"
    schema_version: int = LEDGER_SCHEMA_VERSION
    artifact_class: str = Field(min_length=1, max_length=128)
    recorded_at: datetime
    assessment: RetentionAssessmentRecord

    @property
    def artifact_ref(self) -> ArtifactRef:
        return self.assessment.provenance.artifact_ref


class ControlEntry(_Strict):
    """A human retention control for one artifact (all versions): Hold, its release, or Keep."""

    entry: Literal["control"] = "control"
    schema_version: int = LEDGER_SCHEMA_VERSION
    kind: ControlKind
    artifact_id: str = Field(min_length=1, max_length=256)
    actor: str = Field(min_length=1, max_length=128)
    recorded_at: datetime
    #: For ``keep`` only: the end of the postponement, fixed from the profile when recorded.
    keep_until: datetime | None = None


class CandidateStatus(_Strict):
    """The derived candidate status of one artifact version. Information only; authorizes nothing."""

    artifact_ref: ArtifactRef
    artifact_class: str | None
    is_candidate: bool
    reason: CandidateReason
    profile_version: int
    assessed_at: datetime | None
    band: str | None
    confidence: float | None
    rationale: str | None
    #: Evidence ids of the same assessment the other fields come from.
    evidence_ids: tuple[str, ...] = ()
    evaluated_at: datetime


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("retention ledger timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _now() -> datetime:
    return datetime.now(UTC)


class RetentionLedger:
    """Append-only ledger of assessments and Hold/Keep controls, with derived candidate status.

    The ledger writes only to its own file. It exposes no delete, move, archive or reclaim
    operation, and candidate status is never an input to any effect in v1 (D5).
    """

    def __init__(
        self,
        path: Path | str,
        *,
        profile: RetentionPolicyProfile | None = None,
        clock: Callable[[], datetime] = _now,
        class_excluded: ClassExclusion | None = None,
        ineligible_while_open: IneligibleWhileOpen | None = None,
    ) -> None:
        self.path = Path(path)
        self.profile = profile if profile is not None else load_policy_profile()
        self._clock = clock
        self._class_excluded = class_excluded or (lambda _artifact_class: False)
        self._ineligible_while_open = ineligible_while_open or (lambda _ref: False)

    # -- writes ---------------------------------------------------------------------------------

    def record_assessment(
        self, assessment: RetentionAssessmentRecord, *, artifact_class: str
    ) -> AssessmentEntry:
        """Store one assessment as its own record. Never overwrites an earlier record."""
        entry = AssessmentEntry(
            artifact_class=artifact_class,
            recorded_at=_utc(self._clock()),
            assessment=assessment,
        )
        self._append(entry)
        return entry

    def place_hold(self, artifact_id: str, *, actor: str) -> ControlEntry:
        """Place a Hold: the artifact is excluded from candidacy until the hold is released."""
        return self._control("hold", artifact_id, actor=actor)

    def release_hold(self, artifact_id: str, *, actor: str) -> ControlEntry:
        """Release a Hold. Candidacy is decided again from the latest assessment."""
        return self._control("release", artifact_id, actor=actor)

    def keep(self, artifact_id: str, *, actor: str) -> ControlEntry:
        """Keep: postpone candidacy for the profile's number of review cycles."""
        now = _utc(self._clock())
        postpone = timedelta(
            days=self.profile.review.cadence_days * self.profile.review.keep_postpone_cycles
        )
        entry = ControlEntry(
            kind="keep",
            artifact_id=artifact_id,
            actor=actor,
            recorded_at=now,
            keep_until=now + postpone,
        )
        self._append(entry)
        return entry

    def _control(self, kind: ControlKind, artifact_id: str, *, actor: str) -> ControlEntry:
        entry = ControlEntry(
            kind=kind, artifact_id=artifact_id, actor=actor, recorded_at=_utc(self._clock())
        )
        self._append(entry)
        return entry

    def _append(self, entry: AssessmentEntry | ControlEntry) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = entry.model_dump_json() + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    # -- reads ----------------------------------------------------------------------------------

    def entries(self) -> list[AssessmentEntry | ControlEntry]:
        """Read every record in append order. A malformed line raises, never skips."""
        if not self.path.exists():
            return []
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RetentionLedgerCorruptError(f"{self.path}: cannot read ledger: {exc}") from exc
        result: list[AssessmentEntry | ControlEntry] = []
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            result.append(self._parse(line, number))
        return result

    def _parse(self, line: str, number: int) -> AssessmentEntry | ControlEntry:
        try:
            data = json.loads(line)
            kind = data.get("entry") if isinstance(data, dict) else None
            if kind == "assessment":
                entry: AssessmentEntry | ControlEntry = AssessmentEntry.model_validate(data)
            elif kind == "control":
                entry = ControlEntry.model_validate(data)
            else:
                raise ValueError(f"unknown entry kind {kind!r}")
            if entry.schema_version != LEDGER_SCHEMA_VERSION:
                raise ValueError(f"unsupported ledger schema version {entry.schema_version}")
            if isinstance(entry, ControlEntry) and (entry.kind == "keep") != (
                entry.keep_until is not None
            ):
                raise ValueError("keep_until is required for keep and only for keep")
        except (ValueError, ValidationError) as exc:
            raise RetentionLedgerCorruptError(
                f"{self.path}: line {number} is not a valid ledger record: {exc}"
            ) from exc
        return entry

    def assessments_for(self, artifact_ref: ArtifactRef) -> list[AssessmentEntry]:
        """Every stored assessment of exactly this artifact version, in append order."""
        return [
            entry
            for entry in self.entries()
            if isinstance(entry, AssessmentEntry) and entry.artifact_ref == artifact_ref
        ]

    def candidate_status(self, artifact_ref: ArtifactRef) -> CandidateStatus:
        """Production call site that marks (or refuses) candidacy for one artifact version."""
        return self._status(artifact_ref, self.entries(), _utc(self._clock()))

    def candidates(self) -> list[CandidateStatus]:
        """Every artifact version currently holding candidate status. Read-only."""
        return [status for status in self.statuses() if status.is_candidate]

    def statuses(self) -> list[CandidateStatus]:
        """The status of every assessed artifact version, from one ledger snapshot. Read-only."""
        entries = self.entries()
        now = _utc(self._clock())
        refs: dict[tuple[str, str], ArtifactRef] = {}
        for entry in entries:
            if isinstance(entry, AssessmentEntry):
                ref = entry.artifact_ref
                refs.setdefault((ref.artifact_id, ref.version), ref)
        return [self._status(ref, entries, now) for ref in refs.values()]

    # -- derivation -----------------------------------------------------------------------------

    def _status(
        self,
        artifact_ref: ArtifactRef,
        entries: list[AssessmentEntry | ControlEntry],
        now: datetime,
    ) -> CandidateStatus:
        profile = self.profile
        assessments = [
            entry
            for entry in entries
            if isinstance(entry, AssessmentEntry) and entry.artifact_ref == artifact_ref
        ]
        controls = [
            entry
            for entry in entries
            if isinstance(entry, ControlEntry) and entry.artifact_id == artifact_ref.artifact_id
        ]
        # Latest assessment by assessment time; append order breaks ties.
        latest = max(
            enumerate(assessments),
            key=lambda pair: (pair[1].assessment.assessed_at, pair[0]),
            default=(None, None),
        )[1]

        def status(reason: CandidateReason) -> CandidateStatus:
            record = latest.assessment if latest is not None else None
            return CandidateStatus(
                artifact_ref=artifact_ref,
                artifact_class=latest.artifact_class if latest is not None else None,
                is_candidate=reason == "candidate",
                reason=reason,
                profile_version=profile.version,
                assessed_at=record.assessed_at if record is not None else None,
                band=record.band if record is not None else None,
                confidence=record.confidence if record is not None else None,
                rationale=record.rationale if record is not None else None,
                evidence_ids=record.evidence_ids if record is not None else (),
                evaluated_at=now,
            )

        # Human controls first: a hold wins over any model output, whatever the arrival order.
        if _hold_in_effect(controls):
            return status("hold_in_effect")
        if latest is None:
            return status("not_assessed")
        record = latest.assessment
        assessed_at = _utc(record.assessed_at)
        keep = _latest_keep(controls)
        if keep is not None and keep.keep_until is not None:
            if now < keep.keep_until:
                return status("keep_postponed")
            if assessed_at < keep.keep_until:
                return status("keep_requires_reassessment")
        if self._class_excluded(latest.artifact_class):
            return status("class_excluded")
        if self._ineligible_while_open(artifact_ref):
            return status("ineligible_while_open")
        if record.profile_version != profile.version:
            return status("profile_version_mismatch")
        if assessed_at > now:
            return status("assessment_in_future")
        if now - assessed_at > timedelta(days=profile.assessment.max_age_days):
            return status("stale_assessment")
        if record.outcome != "assessed" or record.band is None or record.confidence is None:
            return status("outcome_not_assessed")
        if record.band != "low":
            return status("band_not_low")
        if record.confidence < profile.candidacy.min_confidence:
            return status("below_min_confidence")
        return status("candidate")


def _ordered(controls: list[ControlEntry]) -> Iterator[ControlEntry]:
    # Control time decides; append order breaks ties, so a late-arriving older control
    # cannot override a newer one.
    yield from (
        entry
        for _, entry in sorted(
            enumerate(controls), key=lambda pair: (_utc(pair[1].recorded_at), pair[0])
        )
    )


def _hold_in_effect(controls: list[ControlEntry]) -> bool:
    held = False
    for entry in _ordered(controls):
        if entry.kind == "hold":
            held = True
        elif entry.kind == "release":
            held = False
    return held


def _latest_keep(controls: list[ControlEntry]) -> ControlEntry | None:
    keeps = [entry for entry in _ordered(controls) if entry.kind == "keep"]
    return keeps[-1] if keeps else None


__all__ = [
    "AssessmentEntry",
    "CandidateStatus",
    "ControlEntry",
    "LEDGER_SCHEMA_VERSION",
    "RetentionLedger",
    "RetentionLedgerCorruptError",
]
