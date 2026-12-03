"""Loader and validator for the shared retention policy profile.

The profile binds the human-editable numbers of
``docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`` (band cut-offs, candidacy confidence,
staleness, review cadence, Keep postponement, evidence factors). Every field is required and
validated; an invalid profile raises :class:`RetentionPolicyProfileError` and is never defaulted.

Owner decision D5 keeps reclaim off: a profile with ``reclaim.enabled: true`` raises
:class:`ReclaimNotPermittedError`. ``pools`` is schema-only and must be empty in v1.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

SUPPORTED_PROFILE_VERSION = 1

DEFAULT_PROFILE_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "retention" / "policy_profile.v1.yaml"
)

# The contract's evidence table, one key per signal row. Order matches the contract.
EVIDENCE_FACTORS: tuple[str, ...] = (
    "uniqueness_and_recoverability",
    "human_effort_and_development",
    "access_frequency_and_recent_use",
    "evergreen_or_long_term_retention",
    "file_size_and_available_storage",
    "source_quality_and_verification_need",
    "transcript_quality_and_raw_audio_value",
    "legal_evidentiary_or_user_stated_need",
    "relations_and_dependencies",
)


class RetentionPolicyProfileError(ValueError):
    """The retention policy profile is missing, unreadable or invalid."""


class ReclaimNotPermittedError(RetentionPolicyProfileError):
    """The profile enables reclaim, which owner decision D5 does not permit in v1."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BandCutoffs(_Strict):
    high: float = Field(ge=0.0, le=1.0)
    medium: float = Field(ge=0.0, le=1.0)
    low: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _ordered(self) -> BandCutoffs:
        if not self.low < self.medium < self.high:
            raise ValueError("band cut-offs must satisfy low < medium < high")
        return self


class Candidacy(_Strict):
    min_confidence: float = Field(ge=0.0, le=1.0)


class Assessment(_Strict):
    max_age_days: StrictInt = Field(gt=0)


class Review(_Strict):
    cadence_days: StrictInt = Field(gt=0)
    keep_postpone_cycles: StrictInt = Field(ge=1)


class EvidenceFactor(_Strict):
    enabled: StrictBool


class Reclaim(_Strict):
    enabled: StrictBool


class RetentionPolicyProfile(_Strict):
    version: StrictInt
    bands: BandCutoffs
    candidacy: Candidacy
    assessment: Assessment
    review: Review
    evidence_factors: dict[str, EvidenceFactor]
    reclaim: Reclaim
    pools: dict[str, Any]

    @model_validator(mode="after")
    def _contract_rules(self) -> RetentionPolicyProfile:
        if self.version != SUPPORTED_PROFILE_VERSION:
            raise ValueError(
                f"unsupported profile version {self.version}; expected {SUPPORTED_PROFILE_VERSION}"
            )
        unknown = sorted(set(self.evidence_factors) - set(EVIDENCE_FACTORS))
        if unknown:
            raise ValueError(f"unknown evidence factor(s): {', '.join(unknown)}")
        missing = [name for name in EVIDENCE_FACTORS if name not in self.evidence_factors]
        if missing:
            raise ValueError(f"missing evidence factor(s): {', '.join(missing)}")
        if self.pools:
            raise ValueError("pools must be empty in v1 (schema only)")
        return self

    def enabled_factors(self) -> tuple[str, ...]:
        return tuple(name for name in EVIDENCE_FACTORS if self.evidence_factors[name].enabled)


def parse_policy_profile(data: Any, *, source: str = "<data>") -> RetentionPolicyProfile:
    """Validate an already-parsed profile mapping."""
    if not isinstance(data, dict):
        raise RetentionPolicyProfileError(f"{source}: profile must be a mapping")
    reclaim = data.get("reclaim")
    if isinstance(reclaim, dict) and reclaim.get("enabled") is True:
        raise ReclaimNotPermittedError(
            f"{source}: reclaim.enabled: true is refused; v1 assesses and marks only (D5)"
        )
    try:
        return RetentionPolicyProfile.model_validate(data)
    except ValidationError as exc:
        raise RetentionPolicyProfileError(
            f"{source}: invalid retention policy profile: {exc}"
        ) from exc


def load_policy_profile(path: Path | str | None = None) -> RetentionPolicyProfile:
    """Load and validate the retention policy profile from ``path`` (default: shipped v1)."""
    profile_path = Path(path) if path is not None else DEFAULT_PROFILE_PATH
    try:
        text = profile_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RetentionPolicyProfileError(f"{profile_path}: cannot read profile: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RetentionPolicyProfileError(f"{profile_path}: invalid YAML: {exc}") from exc
    return parse_policy_profile(data, source=str(profile_path))
