"""Tests for retention candidate status, holds and Keep postponement (#6717)."""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.retention import candidates as candidates_module
from app.retention.assessor import (
    ArtifactRef,
    AssessmentRequest,
    EvidenceItem,
    LocalModelBinding,
    RetentionAssessmentRecord,
    assess_artifact,
)
from app.retention.candidates import RetentionLedger, RetentionLedgerCorruptError
from app.retention.policy_profile import load_policy_profile

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
AUDIO_CLASS = "meeting_raw_audio"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


class FakeLocalModel:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response

    def complete(self, **_kwargs: Any) -> str:
        return json.dumps(self.response)


def _assess(
    artifact_id: str = "meeting-audio-42",
    version: str = "sha256:abc",
    *,
    at: datetime = T0,
    score: float = 0.2,
    confidence: float = 0.9,
) -> RetentionAssessmentRecord:
    """A real assessor record through the production assessor with a fake local model."""
    request = AssessmentRequest(
        artifact_ref={"artifact_id": artifact_id, "version": version},
        artifact_class=AUDIO_CLASS,
        evidence_bundle=(
            EvidenceItem(
                evidence_id="ev-transcript",
                signal="transcript_quality_and_raw_audio_value",
                value="complete transcript, high quality",
            ),
            EvidenceItem(
                evidence_id="ev-access", signal="access_frequency_and_recent_use", value=0
            ),
        ),
        profile_version=1,
        trace_id="trace-1",
    )
    binding = LocalModelBinding(
        client=FakeLocalModel(
            {
                "score": score,
                "confidence": confidence,
                "rationale": "A complete transcript makes the raw audio replaceable.",
                "evidence_ids": ["ev-transcript", "ev-access"],
                "evidence_conflict": False,
            }
        ),
        model="llama3.1:8b",
    )
    return assess_artifact(request, local_model=binding, clock=lambda: at)


def _ref(artifact_id: str = "meeting-audio-42", version: str = "sha256:abc") -> ArtifactRef:
    return ArtifactRef(artifact_id=artifact_id, version=version)


@pytest.fixture
def clock() -> Clock:
    return Clock(T0)


@pytest.fixture
def ledger(tmp_path: Path, clock: Clock) -> RetentionLedger:
    return RetentionLedger(tmp_path / "retention" / "ledger.jsonl", clock=clock)


def test_record_per_artifact_version(ledger: RetentionLedger, tmp_path: Path) -> None:
    first = _assess(version="v1", at=T0 - timedelta(days=1))
    second = _assess(version="v1", at=T0, score=0.5)
    other_version = _assess(version="v2", at=T0)
    other_artifact = _assess(artifact_id="meeting-audio-7", version="v1", at=T0)
    for record in (first, second, other_version, other_artifact):
        ledger.record_assessment(record, artifact_class=AUDIO_CLASS)

    # Every assessment is its own record; nothing is overwritten or merged.
    assert [e.assessment for e in ledger.assessments_for(_ref(version="v1"))] == [first, second]
    assert [e.assessment for e in ledger.assessments_for(_ref(version="v2"))] == [other_version]
    assert [e.assessment for e in ledger.assessments_for(_ref("meeting-audio-7", "v1"))] == [
        other_artifact
    ]

    # Each version is decided independently: v1's latest (medium) assessment governs v1 only.
    assert ledger.candidate_status(_ref(version="v1")).reason == "band_not_low"
    assert ledger.candidate_status(_ref(version="v2")).is_candidate

    # Durable: a new ledger instance over the same file reads the same records.
    reopened = RetentionLedger(ledger.path, clock=lambda: T0)
    assert len(reopened.entries()) == 4
    assert {
        (c.artifact_ref.artifact_id, c.artifact_ref.version) for c in reopened.candidates()
    } == {
        ("meeting-audio-42", "v2"),
        ("meeting-audio-7", "v1"),
    }


def test_hold_excludes_candidacy(ledger: RetentionLedger, clock: Clock) -> None:
    ledger.record_assessment(_assess(), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).is_candidate

    clock.advance(hours=1)
    ledger.place_hold("meeting-audio-42", actor="vault-owner")
    status = ledger.candidate_status(_ref())
    assert not status.is_candidate and status.reason == "hold_in_effect"
    assert ledger.candidates() == []

    # A hold wins over any model output, including a newer confident Low assessment that arrives
    # after the hold, and an assessment dated before the hold that arrives late.
    clock.advance(hours=1)
    ledger.record_assessment(_assess(at=clock.now, confidence=0.99), artifact_class=AUDIO_CLASS)
    ledger.record_assessment(_assess(at=T0 - timedelta(days=1)), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "hold_in_effect"
    # The hold covers every version of the artifact.
    ledger.record_assessment(
        _assess(version="sha256:new", at=clock.now), artifact_class=AUDIO_CLASS
    )
    assert ledger.candidate_status(_ref(version="sha256:new")).reason == "hold_in_effect"

    # The hold has no age: it stays in effect until released.
    clock.advance(days=365)
    ledger.record_assessment(_assess(at=clock.now), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "hold_in_effect"

    clock.advance(minutes=1)
    ledger.release_hold("meeting-audio-42", actor="vault-owner")
    assert ledger.candidate_status(_ref()).is_candidate


def test_hold_wins_when_controls_arrive_out_of_order(tmp_path: Path, clock: Clock) -> None:
    ledger = RetentionLedger(tmp_path / "ledger.jsonl", clock=clock)
    ledger.record_assessment(_assess(), artifact_class=AUDIO_CLASS)
    # A newer hold, then an older release that arrives late (e.g. synced from another device).
    clock.now = T0 + timedelta(hours=2)
    ledger.place_hold("meeting-audio-42", actor="vault-owner")
    clock.now = T0 + timedelta(hours=1)
    ledger.release_hold("meeting-audio-42", actor="vault-owner")
    clock.now = T0 + timedelta(hours=3)
    assert ledger.candidate_status(_ref()).reason == "hold_in_effect"


def test_keep_postpones_then_reassesses(ledger: RetentionLedger, clock: Clock) -> None:
    profile = load_policy_profile()
    postpone = timedelta(days=profile.review.cadence_days * profile.review.keep_postpone_cycles)
    ledger.record_assessment(_assess(), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).is_candidate

    keep = ledger.keep("meeting-audio-42", actor="vault-owner")
    assert keep.keep_until == T0 + postpone
    assert ledger.candidate_status(_ref()).reason == "keep_postponed"

    # A fresh confident Low assessment during the postponement does not make a candidate.
    clock.advance(days=profile.review.cadence_days)
    ledger.record_assessment(_assess(at=clock.now), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "keep_postponed"

    # After the configured cycles, the item must be assessed again; older assessments do not count.
    clock.now = T0 + postpone
    assert ledger.candidate_status(_ref()).reason == "keep_requires_reassessment"

    # The reassessment applies: a High result keeps it out, a later confident Low marks it.
    ledger.record_assessment(_assess(at=clock.now, score=0.9), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "band_not_low"
    clock.advance(days=1)
    ledger.record_assessment(_assess(at=clock.now), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).is_candidate


def test_stale_assessment_not_candidate_at_call_site(ledger: RetentionLedger, clock: Clock) -> None:
    max_age = timedelta(days=load_policy_profile().assessment.max_age_days)
    record = _assess(at=T0)
    assert record.recommends_candidacy  # the assessor alone would recommend it
    ledger.record_assessment(record, artifact_class=AUDIO_CLASS)

    clock.now = T0 + max_age
    assert ledger.candidate_status(_ref()).is_candidate  # boundary: exactly max age is fresh

    clock.advance(seconds=1)
    status = ledger.candidate_status(_ref())  # production call site that marks candidates
    assert not status.is_candidate and status.reason == "stale_assessment"
    assert ledger.candidates() == []

    # An assessment dated in the future is not fresh either.
    ledger.record_assessment(_assess(at=clock.now + timedelta(days=1)), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "assessment_in_future"


def test_candidacy_requires_low_band_confidence_and_profile(
    ledger: RetentionLedger, clock: Clock
) -> None:
    clock.now = T0 + timedelta(minutes=1)
    ledger.record_assessment(_assess(confidence=0.5), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).reason == "below_min_confidence"
    ledger.record_assessment(
        _assess(at=T0 + timedelta(seconds=1), score=0.5), artifact_class=AUDIO_CLASS
    )
    assert ledger.candidate_status(_ref()).reason == "band_not_low"
    assert ledger.candidate_status(_ref("never-assessed")).reason == "not_assessed"

    other = RetentionLedger(
        ledger.path, clock=clock, profile=_profile_with(version=1, min_conf=0.95)
    )
    ledger.record_assessment(_assess(at=T0 + timedelta(seconds=2)), artifact_class=AUDIO_CLASS)
    assert ledger.candidate_status(_ref()).is_candidate
    assert other.candidate_status(_ref()).reason == "below_min_confidence"


def test_class_exclusion_and_ineligible_while_open(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "ledger.jsonl"
    RetentionLedger(path, clock=clock).record_assessment(_assess(), artifact_class=AUDIO_CLASS)

    excluded = RetentionLedger(path, clock=clock, class_excluded=lambda cls: cls == AUDIO_CLASS)
    assert excluded.candidate_status(_ref()).reason == "class_excluded"

    open_refs = {_ref()}
    session_open = RetentionLedger(path, clock=clock, ineligible_while_open=open_refs.__contains__)
    assert session_open.candidate_status(_ref()).reason == "ineligible_while_open"
    open_refs.clear()
    assert session_open.candidate_status(_ref()).is_candidate


def test_corrupt_ledger_fails_closed(ledger: RetentionLedger) -> None:
    ledger.record_assessment(_assess(), artifact_class=AUDIO_CLASS)
    ledger.place_hold("meeting-audio-42", actor="vault-owner")
    # A truncated hold-release line must not be skipped: that could silently drop a control.
    with ledger.path.open("a", encoding="utf-8") as handle:
        handle.write('{"entry": "control", "kind": "rel')
    with pytest.raises(RetentionLedgerCorruptError):
        ledger.candidate_status(_ref())
    with pytest.raises(RetentionLedgerCorruptError):
        ledger.candidates()


def test_no_reclaim_path_in_v1(ledger: RetentionLedger) -> None:
    profile = load_policy_profile()
    assert profile.reclaim.enabled is False

    # The ledger API offers no effect on artifacts.
    effect_words = ("delete", "remove", "unlink", "move", "archive", "reclaim", "purge")
    public = [name for name in dir(ledger) if not name.startswith("_")]
    assert not [name for name in public if any(word in name for word in effect_words)]

    # No module in the retention package calls a filesystem or storage removal/move primitive.
    forbidden_calls = {
        "unlink",
        "remove",
        "rmdir",
        "rmtree",
        "rename",
        "replace",
        "move",
        "delete",
        "delete_object",
        "reclaim",
        "purge",
        "archive",
    }
    package = Path(candidates_module.__file__).parent
    offenders: list[str] = []
    for source in sorted(package.glob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in forbidden_calls:
                    offenders.append(f"{source.name}:{node.lineno}:{name}")
            if isinstance(node, ast.ImportFrom) and node.module in {"shutil"}:
                offenders.append(f"{source.name}:{node.lineno}:from {node.module}")
            if isinstance(node, ast.Import) and any(a.name == "shutil" for a in node.names):
                offenders.append(f"{source.name}:{node.lineno}:import shutil")
    assert offenders == []

    # And nothing outside the package consumes candidate status except through the read-only
    # candidate view (#6718), which the AST check above already covers (v1: information only).
    app_root = package.parent
    direct_ledger_reference = re.compile(r"retention\.candidates(?!_view)")
    consumers = [
        str(path.relative_to(app_root))
        for path in app_root.rglob("*.py")
        if package not in path.parents
        and direct_ledger_reference.search(path.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert consumers == []


def _profile_with(*, version: int, min_conf: float):  # type: ignore[no-untyped-def]
    profile = load_policy_profile()
    return profile.model_copy(
        update={
            "version": version,
            "candidacy": profile.candidacy.model_copy(update={"min_confidence": min_conf}),
        }
    )
