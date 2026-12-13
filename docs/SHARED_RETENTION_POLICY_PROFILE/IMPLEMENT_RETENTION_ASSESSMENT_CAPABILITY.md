---
name: Implement Retention Assessment Capability
description: Implement the read-only assessor against the R2 contract, reading the R1 profile, so artifacts get a typed value assessment.
task_id: R0-3
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6716"
source_anchor: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
parent_capability: Shared Retention Policy Profile
prerequisites: [R0-1, R0-2]
depends_on: [DEFINE_RETENTION_POLICY_PROFILE.md, SPECIFY_RETENTION_ASSESSMENT_CAPABILITY.md]
can_parallelize_with: []
---

# Implement Retention Assessment Capability

## Purpose

Implement the read-only assessor against the R2 contract, reading the R1 profile, so artifacts get a typed value assessment.

## What This Task Does

- Implement the read-only assessor per the R2 contract. It returns a typed record: score and band, confidence, rationale, evidence, profile version, assessed-at.
- It runs through the existing local model seam only (D2). With no local model available it returns `unavailable`, never a guess. It receives bounded excerpts and metadata, not whole artifacts, and logs no content.
- It reads the R1 profile from its production call site.

## Concretely

Assessing a raw-audio artifact with a good transcript returns band `medium` or `low` with a rationale and evidence ids; with no local model it returns `unavailable`.

## Why This Matters

Invariant: an unavailable assessor means keep placement and retry; it never falls back to age or size.

## Acceptance Criteria

- [ ] The assessor returns score and band, confidence, rationale, evidence, profile version and timestamp.
  - Verify: `tests/retention/test_assessor.py::test_returns_full_typed_record`
- [ ] Missing, conflicting or low-confidence evidence yields no candidacy signal.
  - Verify: `tests/retention/test_assessor.py::test_insufficient_evidence_no_candidacy`
- [ ] Size alone and age alone never lower the band.
  - Verify: `tests/retention/test_assessor.py::test_size_or_age_alone_not_decisive`
- [ ] The assessor never mutates files or storage state and imports no delete or move path.
  - Verify: `tests/retention/test_assessor.py::test_assessor_is_read_only`
- [ ] No external provider is called when only local is configured.
  - Verify: `tests/retention/test_assessor.py::test_no_remote_call_in_local_mode`
- [ ] The assessor reads the profile at its production call site.
  - Verify: `tests/retention/test_assessor_uses_profile.py::test_assessor_reads_profile_at_call_site`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/retention/test_assessor.py tests/retention/test_assessor_uses_profile.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Candidate records and holds (R4); any reclaim; remote assessment.

## Related Docs

- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md`
- `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`

## Related GitHub Issues

One issue implements this task ("Implements SHARED_RETENTION_POLICY_PROFILE/IMPLEMENT_RETENTION_ASSESSMENT_CAPABILITY"); parent hub is the shared retention policy profile contract issue.
TCD hint: Opus / high; LLM boundary and read-only guarantee; fresh_issue_agent, helper budget 0.
