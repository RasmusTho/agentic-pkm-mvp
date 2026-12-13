---
name: Record Retention Candidates And Holds
description: A deterministic layer over assessments that decides candidate status, honors holds and postponement, and never deletes anything.
task_id: R0-4
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6717"
source_anchor: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
parent_capability: Shared Retention Policy Profile
prerequisites: [R0-1, R0-3]
depends_on: [DEFINE_RETENTION_POLICY_PROFILE.md, IMPLEMENT_RETENTION_ASSESSMENT_CAPABILITY.md]
can_parallelize_with: []
---

# Record Retention Candidates And Holds

## Purpose

A deterministic layer over assessments that decides candidate status, honors holds and postponement, and never deletes anything.

## What This Task Does

- Store each assessment as its own record. Candidate status holds only when: band is low AND confidence is at least the profile minimum AND the assessment is fresh AND no hold exists AND the artifact class contract does not exclude it.
- Support `Hold` (until released) and `Keep` (postpones candidacy for the profile's number of cycles). Expose an ineligible-while-open predicate that #6711 supplies for session state.
- Nothing is deleted or moved. The records' storage surface (rebuildable versus durable) is decided in the implementing issue against `docs/SEPARATING_PERSISTENCE_SURFACES/README.md`.

## Concretely

A low-band, high-confidence, fresh assessment without a hold marks a candidate; placing a hold clears it; nothing is moved.

## Why This Matters

Invariant: a hold wins over any model output, including when records arrive out of order.

## Acceptance Criteria

- [ ] One independent record exists per assessed artifact and version.
  - Verify: `tests/retention/test_candidates.py::test_record_per_artifact_version`
- [ ] A hold removes and excludes candidacy until released.
  - Verify: `tests/retention/test_candidates.py::test_hold_excludes_candidacy`
- [ ] Keep postpones candidacy for the configured cycles, then reassessment applies.
  - Verify: `tests/retention/test_candidates.py::test_keep_postpones_then_reassesses`
- [ ] A stale assessment cannot make a candidate, asserted at the production call site that marks candidates.
  - Verify: `tests/retention/test_candidates.py::test_stale_assessment_not_candidate_at_call_site`
- [ ] No code path from candidate status to deletion exists.
  - Verify: `tests/retention/test_candidates.py::test_no_reclaim_path_in_v1`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/retention/test_candidates.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Reclaim, notices and digests, pool thresholds (deferred under D5); the candidate view (R5).

## Related Docs

- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md`
- `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`

## Related GitHub Issues

One issue implements this task ("Implements SHARED_RETENTION_POLICY_PROFILE/RECORD_RETENTION_CANDIDATES_AND_HOLDS"); parent hub is the shared retention policy profile contract issue.
TCD hint: Opus / high; authority and hold semantics, persistence design; fresh_issue_agent, helper budget 0.
