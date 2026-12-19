"""Consume a ContextBundle from orientation (CONTEXT-BUNDLES-03).

Orientation reads a bundle to reconstruct situational state. The frame keeps
facts, inferences, retrieval evidence, candidate actions, and unclassified
items in distinct buckets, preserves per-item role/provenance and exclusions
for human inspection, and refuses to launder bundle authority into write
authorization.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Final, Literal, Optional

from pydantic import BaseModel, Field

from app.context_bundles.schema import (
    ContextBundle,
    ExcludedItem,
    IncludedItem,
    ItemProvenance,
)


class BundleAuthorityViolation(Exception):
    """Raised when a bundle attempts to grant write authority to orientation."""


class OrientationSegment(BaseModel):
    artifact_id: str
    reason: str
    source_role: Optional[str] = None
    provenance: Optional[ItemProvenance] = None
    trust_state: Optional[str] = None
    review_state: Optional[str] = None


OrientationBucket = Literal[
    "fact",
    "inference",
    "retrieval_candidate",
    "candidate_action",
    "unclassified",
]


class OrientationBundleFrame(BaseModel):
    bundle_id: str
    facts: list[OrientationSegment] = Field(default_factory=list)
    inferences: list[OrientationSegment] = Field(default_factory=list)
    retrieval_candidates: list[OrientationSegment] = Field(default_factory=list)
    candidate_actions: list[OrientationSegment] = Field(default_factory=list)
    unclassified: list[OrientationSegment] = Field(default_factory=list)
    exclusions: list[ExcludedItem] = Field(default_factory=list)
    stale: bool = False
    stale_reason: Optional[str] = None
    read_only: bool = True
    may_write: bool = False


ORIENTATION_ROLE_BUCKETS: Final[dict[str, OrientationBucket]] = {
    "fact": "fact",
    "accepted_fact": "fact",
    "confirmed_fact": "fact",
    "inference": "inference",
    "agent_inference": "inference",
    "model_inference": "inference",
    "orientation_inference": "inference",
    "retrieval_candidate": "retrieval_candidate",
    "evidence": "retrieval_candidate",
    "candidate_action": "candidate_action",
    "candidate": "candidate_action",
    "proposal": "candidate_action",
    "action": "candidate_action",
    "next_action": "candidate_action",
}


def _classify(item: IncludedItem) -> OrientationBucket:
    role = (item.source_role or "").strip().lower()
    # Roles are the public classification contract. A missing or unknown role
    # remains uncertain; presentation text is explanatory only.
    return ORIENTATION_ROLE_BUCKETS.get(role, "unclassified")


def _segment(item: IncludedItem) -> OrientationSegment:
    return OrientationSegment(
        artifact_id=item.artifact_id,
        reason=item.reason,
        source_role=item.source_role,
        provenance=item.provenance,
        trust_state=item.trust_state,
        review_state=item.review_state,
    )


def build_orientation_frame_from_bundle(
    bundle: ContextBundle,
    *,
    now: datetime | None = None,
) -> OrientationBundleFrame:
    """Project a ContextBundle into an orientation frame.

    Refuses to consume a bundle that lacks `may_orient` authority or claims
    `may_write=True` — orientation is a non-write surface and must not silently
    upgrade authority or accept bundles not authorized for orientation use.
    """
    if not bundle.authority.may_orient:
        raise BundleAuthorityViolation(
            f"bundle {bundle.id} does not carry may_orient=True; "
            "cannot consume for orientation without explicit orientation authority"
        )
    if bundle.authority.may_write:
        raise BundleAuthorityViolation(
            f"bundle {bundle.id} carries may_write=True; orientation is non-write"
        )
    if "orient" not in bundle.intended_use:
        raise BundleAuthorityViolation(
            f"bundle {bundle.id} intended_use={bundle.intended_use!r} does not include 'orient'; "
            "bundle was not scoped for orientation consumption"
        )

    facts: list[OrientationSegment] = []
    inferences: list[OrientationSegment] = []
    retrieval_candidates: list[OrientationSegment] = []
    candidates: list[OrientationSegment] = []
    unclassified: list[OrientationSegment] = []

    for item in bundle.included:
        bucket = _classify(item)
        segment = _segment(item)
        if bucket == "retrieval_candidate":
            retrieval_candidates.append(segment)
        elif bucket == "candidate_action":
            candidates.append(segment)
        elif bucket == "inference":
            inferences.append(segment)
        elif bucket == "fact":
            facts.append(segment)
        else:
            unclassified.append(segment)

    now = now or datetime.now(tz=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    stale = False
    stale_reason: Optional[str] = None
    if bundle.expiry and bundle.expiry.stale_after is not None:
        stale_after = bundle.expiry.stale_after
        if stale_after.tzinfo is None:
            stale_after = stale_after.replace(tzinfo=timezone.utc)
        if now >= stale_after:
            stale = True
            stale_reason = bundle.expiry.reason

    return OrientationBundleFrame(
        bundle_id=bundle.id,
        facts=facts,
        inferences=inferences,
        retrieval_candidates=retrieval_candidates,
        candidate_actions=candidates,
        unclassified=unclassified,
        exclusions=list(bundle.excluded),
        stale=stale,
        stale_reason=stale_reason,
        read_only=True,
        may_write=False,
    )


__all__ = [
    "BundleAuthorityViolation",
    "ORIENTATION_ROLE_BUCKETS",
    "OrientationBucket",
    "OrientationBundleFrame",
    "OrientationSegment",
    "build_orientation_frame_from_bundle",
]
