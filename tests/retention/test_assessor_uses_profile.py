"""The retention assessor reads the policy profile at its production call site (#6716)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.retention import assessor as assessor_module
from app.retention.assessor import AssessmentRequest, EvidenceItem, LocalModelBinding
from app.retention.policy_profile import DEFAULT_PROFILE_PATH, load_policy_profile


class _Model:
    def __init__(self, score: float, confidence: float) -> None:
        self.payload = {
            "score": score,
            "confidence": confidence,
            "rationale": "Rarely used, easily recreated.",
            "evidence_ids": ["ev-1"],
            "evidence_conflict": False,
        }

    def complete(self, **_kwargs: Any) -> str:
        return json.dumps(self.payload)


def _request() -> AssessmentRequest:
    return AssessmentRequest(
        artifact_ref={"artifact_id": "note-7", "version": "v3"},
        artifact_class="note",
        evidence_bundle=(
            EvidenceItem(
                evidence_id="ev-1", signal="uniqueness_and_recoverability", value="re-creatable"
            ),
        ),
        profile_version=1,
        trace_id="trace-profile",
    )


def test_assessor_reads_profile_at_call_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = yaml.safe_load(DEFAULT_PROFILE_PATH.read_text(encoding="utf-8"))
    data["bands"] = {"high": 0.9, "medium": 0.6, "low": 0.0}
    data["candidacy"] = {"min_confidence": 0.95}
    edited = tmp_path / "policy_profile.yaml"
    edited.write_text(yaml.safe_dump(data), encoding="utf-8")

    calls: list[Any] = []

    def _spy_load(path: Any = None) -> Any:
        calls.append(path)
        return load_policy_profile(edited)

    monkeypatch.setattr(assessor_module, "load_policy_profile", _spy_load)
    binding = LocalModelBinding(client=_Model(score=0.5, confidence=0.9), model="m")

    # No profile is passed: the production entry point must load it.
    record = assessor_module.assess_artifact(_request(), local_model=binding)

    assert calls == [None]
    # 0.5 is Medium under the shipped cut-offs but Low under the edited profile.
    assert record.band == "low"
    # 0.9 confidence passes the shipped 0.75 threshold but not the edited 0.95.
    assert record.recommends_candidacy is False
    assert record.profile_version == 1

    # A disabled factor's evidence is not sent to the model.
    data["evidence_factors"]["uniqueness_and_recoverability"] = {"enabled": False}
    edited.write_text(yaml.safe_dump(data), encoding="utf-8")
    disabled = assessor_module.assess_artifact(_request(), local_model=binding)
    assert disabled.outcome == "insufficient_evidence"
