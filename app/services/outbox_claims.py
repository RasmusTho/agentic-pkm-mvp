"""Compatibility facade for :mod:`app.outbox.claims`."""

from app.outbox import claims as _claims

# Explicit compatibility aliases keep the owner module authoritative.
CLAIM_COLUMNS = _claims.CLAIM_COLUMNS
EffectAlreadyRecorded = _claims.EffectAlreadyRecorded
OUTCOME_APPLIED = _claims.OUTCOME_APPLIED
OUTCOME_NO_EFFECT = _claims.OUTCOME_NO_EFFECT
OutboxClaim = _claims.OutboxClaim
OutboxClaimSchemaMissing = _claims.OutboxClaimSchemaMissing
PHASE_CLAIMED = _claims.PHASE_CLAIMED
PHASE_EFFECT_PENDING = _claims.PHASE_EFFECT_PENDING
PHASE_RECONCILIATION_REQUIRED = _claims.PHASE_RECONCILIATION_REQUIRED
StaleClaimToken = _claims.StaleClaimToken
ack_claim = _claims.ack_claim
claim_next = _claims.claim_next
claimable_scopes = _claims.claimable_scopes
classify_for_activation = _claims.classify_for_activation
disposition_counts = _claims.disposition_counts
drain_blockers = _claims.drain_blockers
drop_quarantined = _claims.drop_quarantined
fenced_effect = _claims.fenced_effect
mark_effect_pending = _claims.mark_effect_pending
mark_reconciliation_required = _claims.mark_reconciliation_required
pending_topic_count = _claims.pending_topic_count
quarantine_claim = _claims.quarantine_claim
quarantine_unclaimed_rows = _claims.quarantine_unclaimed_rows
quarantined_rows = _claims.quarantined_rows
reissue_quarantined = _claims.reissue_quarantined
release_claim = _claims.release_claim
require_claim_schema = _claims.require_claim_schema

__all__ = list(_claims.__all__)
