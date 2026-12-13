---
name: Specify Retention Assessment Capability
description: Write the typed capability contract for artifact retention assessment, which the shared contract names but leaves as follow-on work.
task_id: R0-2
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6715"
source_anchor: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
parent_capability: Shared Retention Policy Profile
prerequisites: []
depends_on: []
can_parallelize_with: [DEFINE_RETENTION_POLICY_PROFILE.md]
---

# Specify Retention Assessment Capability

## Purpose

Write the typed capability contract for artifact retention assessment, which the shared contract names but leaves as follow-on work.

## What This Task Does

- Add a `Retention assessment capability contract` section to `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md` in the `docs/CAPABILITY_CONTRACT_MODEL.md` field shape: inputs (artifact reference, class, bounded evidence bundle, profile version), outputs (relative score and band, confidence, rationale, evidence ids, profile version, assessed-at), read-only authority class, fallback (unavailable or low confidence means no candidacy, keep placement, retry later), provenance, observability (no artifact content in logs), maturity and replacement strategy.
- Update the `Artifact retention assessment` example row in `docs/CAPABILITY_CONTRACT_MODEL.md` to point at the new section; maturity stays Planned until R3 merges.
- Docs only.

## Concretely

The contract section lists inputs, outputs, read-only authority, fallback and observability for the assessor.

## Why This Matters

R3 and #6711 need a typed contract to implement and consume; without it the assessor's authority stays implicit.

## Acceptance Criteria

- [ ] The contract section covers every required capability field and states read-only authority.
  - Verify: diff of `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md` adds a `Retention assessment capability contract` section
- [ ] The capability model example row points at the new section.
  - Verify: diff of `docs/CAPABILITY_CONTRACT_MODEL.md` updates the `Artifact retention assessment` example row

## How to Verify (Pre-Merge)

- `git diff -- docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md docs/CAPABILITY_CONTRACT_MODEL.md`
- `python3 scripts/docs_guard.py`
- CI: required checks green on the head SHA.

## Out of Scope

- Implementation (R3); profile file (R1); candidate semantics (R4).

## Related Docs

- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md`
- `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`

## Related GitHub Issues

One issue implements this task ("Implements SHARED_RETENTION_POLICY_PROFILE/SPECIFY_RETENTION_ASSESSMENT_CAPABILITY"); parent hub is the shared retention policy profile contract issue.
TCD hint: Opus / medium; docs-only capability contract; fresh_issue_agent, helper budget 0.
