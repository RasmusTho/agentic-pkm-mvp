"""Meeting artifact retention assessment (#6711).

Exercises the production call sites: ``assess_meeting_artifacts`` (through the shared assessor
with a fake local model) and ``RetentionLedger.candidate_status`` on the ledger built by
``meeting_retention_ledger``, with the real CDLM session ledger deciding open vs closed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.heimdal import meeting_ledger
from app.retention import meeting_artifacts as meeting_retention
from app.retention.meeting_artifacts import (
    MEETING_ARTIFACT_CLASSES,
    MEETING_RAW_AUDIO,
    MEETING_TRANSCRIPT,
    MeetingArtifact,
    assess_meeting_artifacts,
    meeting_artifact_id,
    meeting_retention_ledger,
    session_is_finalized,
)
from app.retention.assessor import ArtifactRef, EvidenceItem, LocalModelBinding
from app.retention.candidates import AssessmentEntry
from app.retention.policy_profile import load_policy_profile

pytestmark = pytest.mark.not_pg

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
SESSION = "desk-meeting-6711"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class PerClassModel:
    """Fake local model: answers per artifact class and records every call it receives."""

    def __init__(self, judgments: dict[str, tuple[float, float]]) -> None:
        self.judgments = judgments
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, user_input: str, **_kwargs: Any) -> str:
        payload = json.loads(user_input)
        self.calls.append(payload)
        score, confidence = self.judgments[payload["artifact_class"]]
        return json.dumps(
            {
                "score": score,
                "confidence": confidence,
                "rationale": f"Judged {payload['artifact_class']} on its own evidence.",
                "evidence_ids": [item["evidence_id"] for item in payload["evidence"]],
                "evidence_conflict": False,
            }
        )


@pytest.fixture(autouse=True)
def _meeting_ledger_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("HEIMDAL_MEETING_LEDGER_PATH", str(tmp_path / "meeting-ledger.sqlite3"))


def _evidence(artifact_class: str) -> tuple[EvidenceItem, ...]:
    return (
        EvidenceItem(
            evidence_id=f"{artifact_class}-recoverability",
            signal="uniqueness_and_recoverability",
            value=f"{artifact_class} recoverability",
        ),
        EvidenceItem(
            evidence_id=f"{artifact_class}-access",
            signal="access_frequency_and_recent_use",
            value=0,
        ),
    )


def _artifact(artifact_class: str, *, evidence: tuple[EvidenceItem, ...] | None = None):
    return MeetingArtifact(
        session_id=SESSION,
        artifact_class=artifact_class,
        version=f"sha256:{artifact_class}",
        evidence=_evidence(artifact_class) if evidence is None else evidence,
    )


def _binding(model: PerClassModel) -> LocalModelBinding:
    return LocalModelBinding(client=model, model="local-test-model")


def _finalized_session() -> None:
    """Open and close the session in the real ledger; the receipt lookup is patched by callers."""
    meeting_ledger.open_meeting_session(
        session_id=SESSION, device_id="desk-1", ingress_source=meeting_ledger.SOURCE_DESKTOP
    )
    meeting_ledger.close_meeting_session(
        session_id=SESSION, final_seq_count=0, desktop_device_id="desk-1"
    )


def _finalized(session_id: str) -> bool:
    return session_is_finalized(
        session_id, receipt_lookup=lambda _sid: {"finalization_state": "sha256:final"}
    )


def _ledger(tmp_path: Path, clock: Clock, **kwargs: Any):
    return meeting_retention_ledger(
        tmp_path / "retention.jsonl", profile=load_policy_profile(), clock=clock, **kwargs
    )


def test_separate_assessment_per_class(tmp_path: Path) -> None:
    clock = Clock(T0)
    ledger = _ledger(tmp_path, clock, session_finalized=_finalized)
    _finalized_session()
    # Raw audio with a good transcript is lower value than the transcript itself.
    model = PerClassModel(
        {
            "meeting_raw_audio": (0.2, 0.9),
            "meeting_transcript": (0.85, 0.9),
            "meeting_notes": (0.9, 0.9),
            "meeting_context_bundle": (0.5, 0.9),
            "meeting_session_state": (0.1, 0.9),
        }
    )

    entries = assess_meeting_artifacts(
        [_artifact(cls) for cls in MEETING_ARTIFACT_CLASSES],
        ledger=ledger,
        trace_id="trace-6711",
        local_model=_binding(model),
        clock=clock,
    )

    # One assessor call and one stored record per class, each with only its own evidence.
    assert [call["artifact_class"] for call in model.calls] == list(MEETING_ARTIFACT_CLASSES)
    for call in model.calls:
        assert {item["evidence_id"].split("-")[0] for item in call["evidence"]} == {
            call["artifact_class"]
        }
    stored = [entry for entry in ledger.entries() if isinstance(entry, AssessmentEntry)]
    assert stored == entries
    assert [entry.artifact_class for entry in stored] == list(MEETING_ARTIFACT_CLASSES)
    refs = {entry.artifact_ref.artifact_id for entry in stored}
    assert refs == {meeting_artifact_id(SESSION, cls) for cls in MEETING_ARTIFACT_CLASSES}
    bands = {entry.artifact_class: entry.assessment.band for entry in stored}
    assert bands == {
        "meeting_raw_audio": "low",
        "meeting_transcript": "high",
        "meeting_notes": "high",
        "meeting_context_bundle": "medium",
        "meeting_session_state": "low",
    }

    # Candidacy is derived per class: only the Low, confident classes are candidates.
    candidates = {status.artifact_class for status in ledger.candidates()}
    assert candidates == {"meeting_raw_audio", "meeting_session_state"}

    # The same class twice in one call is refused rather than merged.
    with pytest.raises(ValueError):
        assess_meeting_artifacts(
            [_artifact(MEETING_RAW_AUDIO), _artifact(MEETING_RAW_AUDIO)],
            ledger=ledger,
            trace_id="trace-dup",
            local_model=_binding(model),
            clock=clock,
        )


def test_low_confidence_not_candidate(tmp_path: Path) -> None:
    clock = Clock(T0)
    ledger = _ledger(tmp_path, clock, session_finalized=_finalized)
    _finalized_session()
    model = PerClassModel({MEETING_RAW_AUDIO: (0.1, 0.5), MEETING_TRANSCRIPT: (0.1, 0.95)})

    audio, transcript = assess_meeting_artifacts(
        [
            _artifact(MEETING_RAW_AUDIO),
            # Missing evidence: no enabled evidence item at all.
            _artifact(MEETING_TRANSCRIPT, evidence=()),
        ],
        ledger=ledger,
        trace_id="trace-lowconf",
        local_model=_binding(model),
        clock=clock,
    )

    assert audio.assessment.band == "low"
    assert audio.assessment.recommends_candidacy is False
    audio_status = ledger.candidate_status(audio.artifact_ref)
    assert audio_status.is_candidate is False
    assert audio_status.reason == "below_min_confidence"

    assert transcript.assessment.outcome == "insufficient_evidence"
    transcript_status = ledger.candidate_status(transcript.artifact_ref)
    assert transcript_status.is_candidate is False
    assert transcript_status.reason == "outcome_not_assessed"
    # The transcript was never sent to the model: missing evidence is not a guess.
    assert [call["artifact_class"] for call in model.calls] == [MEETING_RAW_AUDIO]
    assert ledger.candidates() == []


def test_hold_excludes(tmp_path: Path) -> None:
    clock = Clock(T0)
    ledger = _ledger(tmp_path, clock, session_finalized=_finalized)
    _finalized_session()
    model = PerClassModel({MEETING_RAW_AUDIO: (0.1, 0.95), MEETING_TRANSCRIPT: (0.1, 0.95)})
    audio, transcript = assess_meeting_artifacts(
        [_artifact(MEETING_RAW_AUDIO), _artifact(MEETING_TRANSCRIPT)],
        ledger=ledger,
        trace_id="trace-hold",
        local_model=_binding(model),
        clock=clock,
    )
    assert ledger.candidate_status(audio.artifact_ref).is_candidate is True

    clock.now = T0 + timedelta(minutes=1)
    ledger.place_hold(audio.artifact_ref.artifact_id, actor="owner")
    held = ledger.candidate_status(audio.artifact_ref)
    assert held.is_candidate is False
    assert held.reason == "hold_in_effect"
    # The hold is per artifact: the transcript of the same meeting is unaffected.
    assert ledger.candidate_status(transcript.artifact_ref).is_candidate is True
    assert {s.artifact_class for s in ledger.candidates()} == {MEETING_TRANSCRIPT}

    clock.now = T0 + timedelta(minutes=2)
    ledger.release_hold(audio.artifact_ref.artifact_id, actor="owner")
    assert ledger.candidate_status(audio.artifact_ref).is_candidate is True


def test_open_session_not_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(T0)
    receipts: dict[str, dict[str, str]] = {}
    monkeypatch.setattr(
        "app.heimdal.meeting_finalization.latest_receipt",
        lambda session_id, **_kw: receipts.get(session_id),
    )
    # Production default predicate: real session ledger + finalization receipt lookup.
    ledger = _ledger(tmp_path, clock)
    meeting_ledger.open_meeting_session(
        session_id=SESSION, device_id="desk-1", ingress_source=meeting_ledger.SOURCE_DESKTOP
    )
    model = PerClassModel({cls: (0.05, 0.99) for cls in MEETING_ARTIFACT_CLASSES})
    entries = assess_meeting_artifacts(
        [_artifact(cls) for cls in MEETING_ARTIFACT_CLASSES],
        ledger=ledger,
        trace_id="trace-open",
        local_model=_binding(model),
        clock=clock,
    )

    def reasons() -> set[str]:
        return {ledger.candidate_status(entry.artifact_ref).reason for entry in entries}

    # Open session: every class is ineligible despite a confident Low assessment.
    assert reasons() == {"ineligible_while_open"}
    assert ledger.candidates() == []

    # Closed but not finalized: still not a candidate.
    meeting_ledger.close_meeting_session(
        session_id=SESSION, final_seq_count=0, desktop_device_id="desk-1"
    )
    assert reasons() == {"ineligible_while_open"}

    # Finalized: each class becomes a candidate on its own assessment.
    receipts[SESSION] = {"finalization_state": "sha256:final"}
    assert reasons() == {"candidate"}
    assert len(ledger.candidates()) == len(MEETING_ARTIFACT_CLASSES)

    # A session the ledger has never seen, or a failing lookup, fails closed.
    unknown = ArtifactRef(
        artifact_id=meeting_artifact_id("never-opened", MEETING_RAW_AUDIO), version="v1"
    )
    assert session_is_finalized("never-opened") is False

    def _boom(_session_id: str) -> None:
        raise RuntimeError("ledger down")

    assert session_is_finalized(SESSION, session_lookup=_boom) is False
    assert meeting_retention.meeting_ineligible_while_open()(unknown) is True
    # Non-meeting artifacts are not judged by the meeting predicate.
    other = ArtifactRef(artifact_id="note-42", version="v1")
    assert meeting_retention.meeting_ineligible_while_open()(other) is False


def test_module_exposes_no_deletion_surface() -> None:
    names = {name.lower() for name in dir(meeting_retention)}
    for verb in ("delete", "remove", "reclaim", "purge", "archive", "unlink"):
        assert not any(verb in name for name in names), verb


def test_configured_candidates_view_excludes_open_meeting_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Companion read view opens the configured ledger with the meeting predicate."""
    from app.retention.candidates_view import (
        RETENTION_LEDGER_PATH_ENV,
        read_configured_retention_candidates_view,
    )

    ledger_path = tmp_path / "retention.jsonl"
    monkeypatch.setenv(RETENTION_LEDGER_PATH_ENV, str(ledger_path))
    monkeypatch.setattr(
        "app.heimdal.meeting_finalization.latest_receipt", lambda _session_id, **_kw: None
    )
    meeting_ledger.open_meeting_session(
        session_id=SESSION, device_id="desk-1", ingress_source=meeting_ledger.SOURCE_DESKTOP
    )
    writer = meeting_retention_ledger(ledger_path, profile=load_policy_profile())
    model = PerClassModel({MEETING_RAW_AUDIO: (0.05, 0.99)})
    assess_meeting_artifacts(
        [_artifact(MEETING_RAW_AUDIO)],
        ledger=writer,
        trace_id="trace-view",
        local_model=_binding(model),
    )

    view = read_configured_retention_candidates_view()
    assert view.state == "ok"
    assert view.candidates == ()
