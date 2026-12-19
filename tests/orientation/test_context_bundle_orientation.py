from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.context_bundles.schema import (
    AuthorityFlags,
    BundleScope,
    BundleTrigger,
    ContextBundle,
    ExcludedItem,
    ExpiryPosture,
    IncludedItem,
    ItemProvenance,
)
from app.orientation.bundle_consumer import (
    BundleAuthorityViolation,
    OrientationBundleFrame,
    build_orientation_frame_from_bundle,
)


_NOW = datetime(2026, 5, 15, 9, 0, 0, tzinfo=timezone.utc)


def _bundle(
    *,
    included: list[IncludedItem] | None = None,
    excluded: list[ExcludedItem] | None = None,
    authority: AuthorityFlags | None = None,
    expiry: ExpiryPosture | None = None,
) -> ContextBundle:
    return ContextBundle(
        id="cb_orient_001",
        created_at=_NOW,
        trigger=BundleTrigger(type="orientation"),
        intended_use=["orient"],
        scope=BundleScope(),
        included=included or [],
        excluded=excluded or [],
        authority=authority
        or AuthorityFlags(may_answer=True, may_orient=True),
        expiry=expiry or ExpiryPosture(),
    )


def _fact_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_fact",
        reason="direct evidence",
        source_role="fact",
        trust_state="reviewed",
        review_state="confirmed",
        provenance=ItemProvenance(origin="vault note"),
    )


def _inferred_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_infer",
        reason="model inference from related notes",
        source_role="inference",
        trust_state="unreviewed",
        provenance=ItemProvenance(origin="agent inference", transformed_by="orientation"),
    )


def _candidate_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_cand",
        reason="candidate next action",
        source_role="candidate_action",
        provenance=ItemProvenance(origin="agent proposal"),
    )


def _retrieval_candidate_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_retrieval_candidate",
        reason="candidate wording is explanatory only",
        source_role="retrieval_candidate",
        provenance=ItemProvenance(origin="retrieval"),
    )


def _unknown_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_unknown",
        reason="candidate next action despite an unknown role",
        source_role="future_role",
        provenance=ItemProvenance(origin="retrieval"),
    )


def _roleless_candidate_wording_item() -> IncludedItem:
    return IncludedItem(
        artifact_id="art_roleless",
        reason="candidate next action without a structured role",
        provenance=ItemProvenance(origin="retrieval"),
    )


def test_orientation_uses_context_bundle():
    bundle = _bundle(included=[_fact_item()])

    frame = build_orientation_frame_from_bundle(bundle, now=_NOW)

    assert isinstance(frame, OrientationBundleFrame)
    assert frame.bundle_id == bundle.id
    # The frame must derive its facts from the bundle, not opaque prompt state.
    assert any(seg.artifact_id == "art_fact" for seg in frame.facts)


def test_orientation_labels_fact_inference_candidate_and_stale_context():
    expiry = ExpiryPosture(
        stale_after=_NOW - timedelta(hours=1),
        reason="snapshot expired",
    )
    bundle = _bundle(
        included=[
            _fact_item(),
            _inferred_item(),
            _retrieval_candidate_item(),
            _candidate_item(),
            _unknown_item(),
            _roleless_candidate_wording_item(),
        ],
        expiry=expiry,
    )

    frame = build_orientation_frame_from_bundle(bundle, now=_NOW)

    fact_ids = {s.artifact_id for s in frame.facts}
    inference_ids = {s.artifact_id for s in frame.inferences}
    retrieval_candidate_ids = {s.artifact_id for s in frame.retrieval_candidates}
    candidate_ids = {s.artifact_id for s in frame.candidate_actions}
    unclassified_ids = {s.artifact_id for s in frame.unclassified}

    assert "art_fact" in fact_ids
    assert "art_infer" in inference_ids
    assert retrieval_candidate_ids == {"art_retrieval_candidate"}
    assert "art_cand" in candidate_ids
    assert unclassified_ids == {"art_unknown", "art_roleless"}
    # The four buckets are distinct — no leakage between them.
    assert fact_ids.isdisjoint(inference_ids)
    assert fact_ids.isdisjoint(candidate_ids)
    assert inference_ids.isdisjoint(candidate_ids)
    assert fact_ids.isdisjoint(retrieval_candidate_ids)
    assert inference_ids.isdisjoint(retrieval_candidate_ids)
    assert candidate_ids.isdisjoint(retrieval_candidate_ids)
    assert unclassified_ids.isdisjoint(
        fact_ids | inference_ids | retrieval_candidate_ids | candidate_ids
    )
    # Stale context is surfaced explicitly, not silently treated as current.
    assert frame.stale is True
    assert frame.stale_reason == "snapshot expired"


def test_orientation_exposes_bundle_provenance_and_exclusions():
    excluded = ExcludedItem(
        artifact_id="art_excluded",
        reason="trust state below threshold",
        trust_state="unreviewed",
        provenance=ItemProvenance(origin="vault note"),
    )
    bundle = _bundle(included=[_fact_item()], excluded=[excluded])

    frame = build_orientation_frame_from_bundle(bundle, now=_NOW)

    # Per-item provenance survives onto the frame so a human can inspect why
    # the orientation frame was assembled.
    fact = next(s for s in frame.facts if s.artifact_id == "art_fact")
    assert fact.provenance is not None
    assert fact.provenance.origin == "vault note"
    # Exclusions are visible on the frame, not dropped silently.
    assert any(ex.artifact_id == "art_excluded" for ex in frame.exclusions)
    assert frame.exclusions[0].reason == "trust state below threshold"


def test_orientation_stale_check_handles_naive_expiry_timestamp():
    # ExpiryPosture allows naive datetimes (no tzinfo). Comparison with an
    # aware `now` must not raise TypeError — naive timestamps are assumed UTC.
    naive_expiry = ExpiryPosture(
        stale_after=datetime(2026, 5, 15, 8, 0, 0),  # no tzinfo
        reason="naive expiry from JSON without offset",
    )
    bundle = _bundle(included=[_fact_item()], expiry=naive_expiry)
    # _NOW is 09:00 UTC, naive stale_after is treated as 08:00 UTC → stale
    frame = build_orientation_frame_from_bundle(bundle, now=_NOW)
    assert frame.stale is True
    assert "naive" in frame.stale_reason


def test_orientation_bundle_remains_non_write_authoritative():
    # Building with may_write=False is fine and frame must remain read-only.
    bundle = _bundle(included=[_fact_item()])
    frame = build_orientation_frame_from_bundle(bundle, now=_NOW)
    assert frame.read_only is True
    assert frame.may_write is False

    # Bundles arriving with may_write=True are rejected — orientation must not
    # silently launder bundle authority into write authorization.
    write_bundle = _bundle(
        included=[_fact_item()],
        authority=AuthorityFlags(may_answer=True, may_orient=True, may_write=True),
    )
    with pytest.raises(BundleAuthorityViolation):
        build_orientation_frame_from_bundle(write_bundle, now=_NOW)

    # Bundles without may_orient are rejected — orientation must not silently
    # upgrade a bundle not authorized for orientation use (e.g. may_answer only).
    no_orient_bundle = _bundle(
        included=[_fact_item()],
        authority=AuthorityFlags(may_answer=True, may_orient=False),
    )
    with pytest.raises(BundleAuthorityViolation):
        build_orientation_frame_from_bundle(no_orient_bundle, now=_NOW)


def test_orientation_rejects_bundle_not_scoped_for_orient():
    # A bundle may carry may_orient=True but intended_use is part of the
    # scoping contract — consuming it for orientation when it was scoped only
    # for answering silently violates that contract.
    answer_only_bundle = ContextBundle(
        id="cb_answer_only",
        created_at=_NOW,
        trigger=BundleTrigger(type="retrieval"),
        intended_use=["answer"],
        scope=BundleScope(),
        included=[_fact_item()],
        excluded=[],
        authority=AuthorityFlags(may_answer=True, may_orient=True),
        expiry=ExpiryPosture(),
    )
    with pytest.raises(BundleAuthorityViolation, match="intended_use"):
        build_orientation_frame_from_bundle(answer_only_bundle, now=_NOW)

    # Multi-use bundles that include "orient" are accepted.
    multi_bundle = ContextBundle(
        id="cb_multi",
        created_at=_NOW,
        trigger=BundleTrigger(type="orientation"),
        intended_use=["answer", "orient"],
        scope=BundleScope(),
        included=[_fact_item()],
        excluded=[],
        authority=AuthorityFlags(may_answer=True, may_orient=True),
        expiry=ExpiryPosture(),
    )
    frame = build_orientation_frame_from_bundle(multi_bundle, now=_NOW)
    assert frame.bundle_id == multi_bundle.id


def test_orientation_normalizes_naive_caller_now():
    # If the caller passes a naive `now`, the comparison must not raise TypeError.
    # Naive now is treated as UTC — matches the same convention as stale_after.
    naive_now = datetime(2026, 5, 15, 10, 0, 0)  # no tzinfo, 1h after _NOW
    expiry = ExpiryPosture(
        stale_after=_NOW + timedelta(hours=2),
        reason="still fresh relative to naive now",
    )
    bundle = _bundle(included=[_fact_item()], expiry=expiry)
    # Must not raise TypeError from naive vs. aware comparison.
    frame = build_orientation_frame_from_bundle(bundle, now=naive_now)
    assert frame.stale is False

    # Naive now past stale_after also resolves correctly.
    past_naive_now = datetime(2026, 5, 15, 8, 0, 0)  # 1h before _NOW
    stale_expiry = ExpiryPosture(
        stale_after=datetime(2026, 5, 15, 7, 30, 0, tzinfo=timezone.utc),
        reason="stale relative to naive now",
    )
    stale_bundle = _bundle(included=[_fact_item()], expiry=stale_expiry)
    stale_frame = build_orientation_frame_from_bundle(stale_bundle, now=past_naive_now)
    assert stale_frame.stale is True
