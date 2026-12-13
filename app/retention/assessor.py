"""Read-only artifact retention assessor (capability ``artifact_retention_assessment``).

Implements ``docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
capability contract``. One call assesses one artifact version from a bounded evidence bundle and
returns one typed :class:`RetentionAssessmentRecord`. The record is information only: it never
sets candidate status, applies or releases Keep/Hold, moves, archives or deletes anything.

Owner decisions bind this module:

- D2 local-only: inference runs only through the loopback-only Ollama adapter
  (:class:`app.model_access.ollama_http.OllamaHttpAdapter`). With no local model configured,
  reachable or valid, the outcome is ``unavailable``. There is no remote fallback and no guess.
- D5 assess and mark only: nothing here can reclaim; the profile loader refuses reclaim.

Deterministic guards around the model:

- Missing (empty after disabled factors are dropped) or conflicting evidence yields
  ``insufficient_evidence``; a confidence below the profile's ``candidacy.min_confidence`` yields
  an ``assessed`` record without a candidacy recommendation.
- Size alone and age alone never lower the band: a judgment below High that relies only on
  size/storage or age evidence is returned as ``insufficient_evidence``.
- The band is derived from the score by the profile's cut-offs, never taken from the model.

Logging carries identifiers, classes and outcome fields only, never excerpts or rationale text.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from app.llm.endpoints import resolve_ollama_base_url
from app.model_access.ollama_http import OllamaHttpAdapter, OllamaHttpError
from app.retention.policy_profile import (
    EVIDENCE_FACTORS,
    RetentionPolicyProfile,
    load_policy_profile,
)

CAPABILITY_NAME = "artifact_retention_assessment"
CAPABILITY_VERSION = "1"
LOCAL_PROVIDER = "ollama-local"

#: Environment variable naming the local model the assessor uses. Unset means unavailable.
ASSESSOR_MODEL_ENV = "RETENTION_ASSESSOR_MODEL"
#: Exact hostnames the operator declares host-local for the assessor's Ollama endpoint, such as a
#: Compose service on this host's own network (#6807). Comma-separated. Unset means loopback
#: only; this never widens silently, like ``HEIMDAL_SCREEN_VISION_HOST_LOCAL_HOSTS``.
ASSESSOR_HOST_LOCAL_HOSTS_ENV = "RETENTION_ASSESSOR_HOST_LOCAL_HOSTS"

#: Metadata signal for time since creation. The contract allows it as evidence but never as a
#: deletion clock; it is not a profile evidence factor and cannot be switched off.
AGE_SIGNAL = "artifact_age"
#: Signals that alone must never lower the band (contract: size alone never lowers importance;
#: there is no age-based expiry).
SIZE_OR_AGE_SIGNALS: frozenset[str] = frozenset({"file_size_and_available_storage", AGE_SIGNAL})

MAX_EVIDENCE_ITEMS = 32
MAX_EXCERPT_CHARS = 1_000
MAX_RATIONALE_CHARS = 600
MAX_OUTPUT_TOKENS = 512

Outcome = Literal["assessed", "unavailable", "insufficient_evidence"]
Band = Literal["high", "medium", "low"]

logger = logging.getLogger(__name__)


class UnknownProfileVersionError(ValueError):
    """The request names a profile version the loaded profile does not provide (refused)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ArtifactRef(_Strict):
    """Exactly one artifact version: a stable id plus a version or content digest."""

    artifact_id: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=256)

    @field_validator("artifact_id")
    @classmethod
    def _no_glob(cls, value: str) -> str:
        if any(ch in value for ch in "*?["):
            raise ValueError("artifact_id must name one artifact, not a glob")
        return value


class EvidenceItem(_Strict):
    """One bounded evidence item: metadata value and/or a short excerpt, never a whole artifact."""

    evidence_id: str = Field(min_length=1, max_length=128)
    signal: str
    value: str | float | int | bool | None = None
    excerpt: str | None = Field(default=None, max_length=MAX_EXCERPT_CHARS)

    @field_validator("signal")
    @classmethod
    def _known_signal(cls, value: str) -> str:
        if value not in EVIDENCE_FACTORS and value != AGE_SIGNAL:
            raise ValueError(f"unknown evidence signal: {value}")
        return value

    @field_validator("value")
    @classmethod
    def _bounded_value(cls, value: Any) -> Any:
        if isinstance(value, str) and len(value) > MAX_EXCERPT_CHARS:
            raise ValueError("evidence value exceeds the excerpt bound")
        return value

    @property
    def has_content(self) -> bool:
        """True when the item carries a usable value or excerpt; an id plus a signal is not evidence."""
        if isinstance(self.value, str):
            if self.value.strip():
                return True
        elif self.value is not None:
            return True
        return bool(self.excerpt and self.excerpt.strip())


class AssessmentRequest(_Strict):
    artifact_ref: ArtifactRef
    artifact_class: str = Field(min_length=1, max_length=128)
    evidence_bundle: tuple[EvidenceItem, ...] = Field(max_length=MAX_EVIDENCE_ITEMS)
    profile_version: int
    trace_id: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _unique_evidence_ids(self) -> AssessmentRequest:
        ids = [item.evidence_id for item in self.evidence_bundle]
        if len(ids) != len(set(ids)):
            raise ValueError("evidence_id values must be unique within a bundle")
        return self


class AssessmentProvenance(_Strict):
    capability: str
    capability_version: str
    provider: str | None
    model: str | None
    artifact_ref: ArtifactRef
    profile_version: int
    evidence_ids: tuple[str, ...]
    assessed_at: datetime
    trace_id: str


class RetentionAssessmentRecord(_Strict):
    """The typed assessment record. Only ``assessed`` carries a score, band and confidence."""

    outcome: Outcome
    score: float | None
    band: Band | None
    confidence: float | None
    rationale: str
    evidence_ids: tuple[str, ...]
    profile_version: int
    assessed_at: datetime
    provenance: AssessmentProvenance
    #: True only for a confident, fresh Low assessment. A recommendation that policy may mark the
    #: artifact as a candidate; never a decision, hold override or effect.
    recommends_candidacy: StrictBool
    #: Secret- and content-free reason class for a non-assessed outcome.
    reason: str | None = None


class LocalModel(Protocol):
    """The local inference seam: the subset of ``OllamaHttpAdapter`` this capability uses."""

    def complete(
        self,
        *,
        model: str,
        trusted_instructions: str,
        user_input: str,
        output_schema: dict[str, Any] | None,
        literal_system_role_required: bool,
        max_output_tokens: int | None = None,
    ) -> str: ...


class LocalModelBinding(_Strict):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    client: Any
    model: str = Field(min_length=1)


def local_model_from_env() -> LocalModelBinding | None:
    """Bind the loopback-only Ollama adapter from the environment, or ``None`` if unavailable.

    Reads only the Ollama-specific host variables (never the OpenAI-compatible fallback) and
    ``RETENTION_ASSESSOR_MODEL``. The adapter refuses any origin that is neither loopback nor a
    hostname declared in ``RETENTION_ASSESSOR_HOST_LOCAL_HOSTS``, so an undeclared remote or
    container-network endpoint yields ``None`` (outcome ``unavailable``), never a remote call.
    """
    import os

    model = os.getenv(ASSESSOR_MODEL_ENV, "").strip()
    base_url = resolve_ollama_base_url(strip_v1=True, include_openai_fallback=False)
    if not model or not base_url:
        return None
    declared = frozenset(
        item.strip().lower()
        for item in os.getenv(ASSESSOR_HOST_LOCAL_HOSTS_ENV, "").split(",")
        if item.strip()
    )
    try:
        adapter = OllamaHttpAdapter(
            base_url=base_url, max_output_bytes=64_000, host_local_hosts=declared
        )
    except ValueError:
        return None
    return LocalModelBinding(client=adapter, model=model)


_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["score", "confidence", "rationale", "evidence_ids", "evidence_conflict"],
    "properties": {
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "rationale": {"type": "string", "minLength": 1, "maxLength": MAX_RATIONALE_CHARS},
        "evidence_ids": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": MAX_EVIDENCE_ITEMS,
        },
        "evidence_conflict": {"type": "boolean"},
    },
}

_INSTRUCTIONS = (
    "You assess how valuable it is to keep one stored artifact, relative to other stored "
    "material. Make a reasoned trade-off across the evidence items; do not sum them "
    "mechanically. Hard-to-recover, human-worked, often-used, evergreen, depended-on, or "
    "verification-relevant material is more valuable to keep. File size and available storage "
    "estimate reclaimable space and never lower importance on their own. Age is never a reason "
    "to lower importance on its own. Return a relative score in [0, 1] (1 = most valuable to "
    "keep), your confidence in [0, 1], a short rationale that does not quote artifact content "
    "beyond the given excerpts, the evidence_ids you relied on, and evidence_conflict=true if "
    "the evidence contradicts itself. Your output is information only; it authorizes nothing."
)


class _ModelJudgment(_Strict):
    score: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = Field(min_length=1, max_length=MAX_RATIONALE_CHARS)
    evidence_ids: tuple[str, ...] = Field(min_length=1, max_length=MAX_EVIDENCE_ITEMS)
    evidence_conflict: StrictBool


def band_for_score(score: float, profile: RetentionPolicyProfile) -> Band:
    """Interpret a relative score into a band using the profile's cut-offs."""
    if score >= profile.bands.high:
        return "high"
    if score >= profile.bands.medium:
        return "medium"
    return "low"


def _now() -> datetime:
    return datetime.now(UTC)


def assess_artifact(
    request: AssessmentRequest,
    *,
    local_model: LocalModelBinding | None = None,
    profile: RetentionPolicyProfile | None = None,
    clock: Callable[[], datetime] = _now,
) -> RetentionAssessmentRecord:
    """Assess one artifact version. Production call site: loads the profile and local model.

    ``profile`` defaults to the shipped, validated policy profile; ``local_model`` defaults to the
    environment binding. Raises :class:`UnknownProfileVersionError` when the request names a
    profile version other than the loaded one; every other failure becomes a non-candidate record.
    """
    if profile is None:
        profile = load_policy_profile()
    if request.profile_version != profile.version:
        raise UnknownProfileVersionError(
            f"profile version {request.profile_version} is not available "
            f"(loaded: {profile.version})"
        )
    if local_model is None:
        local_model = local_model_from_env()

    started = time.monotonic()
    assessed_at = clock().astimezone(UTC)
    record = _assess(request, local_model, profile, assessed_at)
    _observe(request, record, latency_ms=(time.monotonic() - started) * 1000.0)
    return record


def _assess(
    request: AssessmentRequest,
    local_model: LocalModelBinding | None,
    profile: RetentionPolicyProfile,
    assessed_at: datetime,
) -> RetentionAssessmentRecord:
    enabled = set(profile.enabled_factors()) | {AGE_SIGNAL}
    # An item without a usable value or excerpt is no evidence: it never reaches the guards below,
    # the model input, or a cited evidence id.
    evidence = tuple(
        item for item in request.evidence_bundle if item.signal in enabled and item.has_content
    )
    model_name = local_model.model if local_model is not None else None
    provider = LOCAL_PROVIDER if local_model is not None else None
    # Set once the local model is invoked; provenance names the model only on records after that.
    inferred = False

    def _non_assessed(outcome: Outcome, reason: str, rationale: str) -> RetentionAssessmentRecord:
        return _record(
            request,
            profile,
            assessed_at,
            outcome=outcome,
            reason=reason,
            rationale=rationale,
            provider=provider,
            model=model_name,
            used_model=inferred,
        )

    if not evidence:
        return _non_assessed(
            "insufficient_evidence", "no_evidence", "No enabled evidence was provided."
        )
    if all(item.signal in SIZE_OR_AGE_SIGNALS for item in evidence):
        return _non_assessed(
            "insufficient_evidence",
            "size_or_age_only",
            "Only size/storage or age evidence was provided; that alone never lowers value.",
        )
    if local_model is None:
        return _non_assessed(
            "unavailable", "local_model_unconfigured", "No local model is available."
        )

    inferred = True
    try:
        raw = local_model.client.complete(
            model=local_model.model,
            trusted_instructions=_INSTRUCTIONS,
            user_input=_model_input(request, evidence, profile),
            output_schema=_OUTPUT_SCHEMA,
            literal_system_role_required=True,
            max_output_tokens=MAX_OUTPUT_TOKENS,
        )
    except OllamaHttpError as exc:
        return _non_assessed("unavailable", exc.failure_code, "The local model failed.")
    except Exception:  # noqa: BLE001 - any seam failure is a safe `unavailable`, never a guess.
        return _non_assessed("unavailable", "local_model_error", "The local model failed.")

    try:
        judgment = _ModelJudgment.model_validate(json.loads(raw))
    except Exception:  # noqa: BLE001 - invalid model output is `unavailable` per contract.
        return _non_assessed(
            "unavailable", "model_output_invalid", "The local model output did not validate."
        )

    by_id = {item.evidence_id: item for item in evidence}
    if not set(judgment.evidence_ids) <= set(by_id):
        return _non_assessed(
            "unavailable",
            "model_output_invalid",
            "The local model cited evidence that was not provided.",
        )
    if judgment.evidence_conflict:
        return _non_assessed(
            "insufficient_evidence", "conflicting_evidence", "The evidence is conflicting."
        )

    band = band_for_score(judgment.score, profile)
    cited_signals = {by_id[evidence_id].signal for evidence_id in judgment.evidence_ids}
    if band != "high" and cited_signals <= SIZE_OR_AGE_SIGNALS:
        return _non_assessed(
            "insufficient_evidence",
            "size_or_age_only",
            "The judgment relied only on size/storage or age evidence; that alone never "
            "lowers value.",
        )

    recommends = band == "low" and judgment.confidence >= profile.candidacy.min_confidence
    return _record(
        request,
        profile,
        assessed_at,
        outcome="assessed",
        reason=None if recommends or band != "low" else "below_min_confidence",
        rationale=judgment.rationale,
        provider=provider,
        model=model_name,
        used_model=True,
        score=judgment.score,
        band=band,
        confidence=judgment.confidence,
        evidence_ids=judgment.evidence_ids,
        recommends_candidacy=recommends,
    )


def _model_input(
    request: AssessmentRequest, evidence: tuple[EvidenceItem, ...], profile: RetentionPolicyProfile
) -> str:
    return json.dumps(
        {
            "artifact_class": request.artifact_class,
            "considered_factors": list(profile.enabled_factors()),
            "evidence": [
                {
                    "evidence_id": item.evidence_id,
                    "signal": item.signal,
                    "value": item.value,
                    "excerpt": item.excerpt,
                }
                for item in evidence
            ],
        },
        ensure_ascii=False,
    )


def _record(
    request: AssessmentRequest,
    profile: RetentionPolicyProfile,
    assessed_at: datetime,
    *,
    outcome: Outcome,
    reason: str | None,
    rationale: str,
    provider: str | None,
    model: str | None,
    used_model: bool,
    score: float | None = None,
    band: Band | None = None,
    confidence: float | None = None,
    evidence_ids: tuple[str, ...] = (),
    recommends_candidacy: bool = False,
) -> RetentionAssessmentRecord:
    return RetentionAssessmentRecord(
        outcome=outcome,
        score=score,
        band=band,
        confidence=confidence,
        rationale=rationale,
        evidence_ids=evidence_ids,
        profile_version=profile.version,
        assessed_at=assessed_at,
        provenance=AssessmentProvenance(
            capability=CAPABILITY_NAME,
            capability_version=CAPABILITY_VERSION,
            provider=provider if used_model else None,
            model=model if used_model else None,
            artifact_ref=request.artifact_ref,
            profile_version=profile.version,
            evidence_ids=evidence_ids,
            assessed_at=assessed_at,
            trace_id=request.trace_id,
        ),
        recommends_candidacy=recommends_candidacy,
        reason=reason,
    )


def _observe(
    request: AssessmentRequest, record: RetentionAssessmentRecord, *, latency_ms: float
) -> None:
    """Emit identifiers, classes and outcome fields only; never excerpts or rationale."""
    logger.info(
        "retention_assessment",
        extra={
            "capability": CAPABILITY_NAME,
            "trace_id": request.trace_id,
            "artifact_id": request.artifact_ref.artifact_id,
            "artifact_class": request.artifact_class,
            "outcome": record.outcome,
            "reason": record.reason,
            "band": record.band,
            "confidence": record.confidence,
            "profile_version": record.profile_version,
            "recommends_candidacy": record.recommends_candidacy,
            "latency_ms": round(latency_ms, 3),
        },
    )


__all__ = [
    "AGE_SIGNAL",
    "ASSESSOR_MODEL_ENV",
    "CAPABILITY_NAME",
    "ArtifactRef",
    "AssessmentRequest",
    "EvidenceItem",
    "LocalModelBinding",
    "RetentionAssessmentRecord",
    "UnknownProfileVersionError",
    "assess_artifact",
    "band_for_score",
    "local_model_from_env",
]
