"""Tests for the shared retention policy profile loader (#6714)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from app.retention.policy_profile import (
    DEFAULT_PROFILE_PATH,
    EVIDENCE_FACTORS,
    ReclaimNotPermittedError,
    RetentionPolicyProfileError,
    load_policy_profile,
    parse_policy_profile,
)


def _shipped() -> dict:
    return yaml.safe_load(DEFAULT_PROFILE_PATH.read_text(encoding="utf-8"))


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "policy_profile.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_profile_loads_and_exposes_version() -> None:
    profile = load_policy_profile()

    assert profile.version == 1
    assert profile.reclaim.enabled is False
    assert profile.pools == {}
    assert profile.bands.low < profile.bands.medium < profile.bands.high
    assert 0.0 <= profile.candidacy.min_confidence <= 1.0
    assert profile.assessment.max_age_days > 0
    assert profile.review.cadence_days > 0
    assert profile.review.keep_postpone_cycles >= 1
    assert set(profile.evidence_factors) == set(EVIDENCE_FACTORS)


def test_profile_edits_take_effect_without_code_change(tmp_path: Path) -> None:
    data = _shipped()
    data["candidacy"]["min_confidence"] = 0.9
    data["evidence_factors"]["file_size_and_available_storage"]["enabled"] = False

    profile = load_policy_profile(_write(tmp_path, data))

    assert profile.candidacy.min_confidence == 0.9
    assert "file_size_and_available_storage" not in profile.enabled_factors()


def test_integer_band_cutoffs_accepted(tmp_path: Path) -> None:
    data = _shipped()
    data["bands"] = {"high": 1, "medium": 0.5, "low": 0}

    assert load_policy_profile(_write(tmp_path, data)).bands.high == 1.0


def _drop_band(d: dict) -> None:
    del d["bands"]["medium"]


def _confidence_out_of_range(d: dict) -> None:
    d["candidacy"]["min_confidence"] = 1.5


def _unknown_factor(d: dict) -> None:
    d["evidence_factors"]["age_since_creation"] = {"enabled": True}


def _missing_factor(d: dict) -> None:
    del d["evidence_factors"]["relations_and_dependencies"]


def _unordered_bands(d: dict) -> None:
    d["bands"]["medium"] = 0.9


def _unknown_top_level(d: dict) -> None:
    d["max_file_age_days"] = 30


def _wrong_version(d: dict) -> None:
    d["version"] = 2


def _nonempty_pools(d: dict) -> None:
    d["pools"] = {"local": {"threshold": 0.9}}


def _missing_reclaim(d: dict) -> None:
    del d["reclaim"]


def _string_factor_switch(d: dict) -> None:
    d["evidence_factors"]["relations_and_dependencies"]["enabled"] = "yes"


@pytest.mark.parametrize(
    "mutate",
    [
        _drop_band,
        _confidence_out_of_range,
        _unknown_factor,
        _missing_factor,
        _unordered_bands,
        _unknown_top_level,
        _wrong_version,
        _nonempty_pools,
        _missing_reclaim,
        _string_factor_switch,
    ],
)
def test_invalid_profile_rejected(tmp_path: Path, mutate) -> None:
    data = copy.deepcopy(_shipped())
    mutate(data)

    with pytest.raises(RetentionPolicyProfileError):
        load_policy_profile(_write(tmp_path, data))


def test_invalid_profile_rejected_for_non_mapping_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(RetentionPolicyProfileError):
        parse_policy_profile(["not", "a", "mapping"])
    with pytest.raises(RetentionPolicyProfileError):
        load_policy_profile(tmp_path / "absent.yaml")


def test_reclaim_enabled_refused(tmp_path: Path) -> None:
    data = _shipped()
    data["reclaim"]["enabled"] = True

    with pytest.raises(ReclaimNotPermittedError, match="reclaim.enabled"):
        load_policy_profile(_write(tmp_path, data))
