---
name: Define Retention Policy Profile
description: Give retention a human-editable, versioned policy profile so thresholds are exposed and editable instead of hidden in code or a prompt.
task_id: R0-1
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6714"
source_anchor: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
parent_capability: Shared Retention Policy Profile
prerequisites: []
depends_on: []
can_parallelize_with: [SPECIFY_RETENTION_ASSESSMENT_CAPABILITY.md]
---

# Define Retention Policy Profile

## Purpose

Give retention a human-editable, versioned policy profile so thresholds are exposed and editable instead of hidden in code or a prompt.

## What This Task Does

- Add a versioned profile file (engineering default: `config/retention/policy_profile.v1.yaml`) with a schema, loader and validator. Fields: profile version; band cut-offs (high, medium, low); minimum confidence for candidacy; maximum assessment age before it is stale; Keep postponement in review cycles; review cadence; the contract's evidence-factor list with per-factor on/off; `reclaim.enabled: false` and an empty `pools:` section (schema only).
- The loader refuses a profile that sets `reclaim.enabled: true` while D5 stands.
- The profile is not an age or size cutoff and does not hide values in a prompt. Do not repurpose `data/context/retention.yaml` (relevance ranking only).

## Concretely

Loading the shipped profile reports `version: 1`; a profile with `reclaim.enabled: true` fails with a named error.

## Why This Matters

Without an editable profile, thresholds live in code and every change needs a deploy; candidacy rules would be invisible to the owner.

## Acceptance Criteria

- [ ] The profile loads, validates and reports its version.
  - Verify: `tests/retention/test_policy_profile.py::test_profile_loads_and_exposes_version`
- [ ] An invalid profile (missing band, confidence out of range, unknown factor) is rejected with a named error and never defaulted silently.
  - Verify: `tests/retention/test_policy_profile.py::test_invalid_profile_rejected`
- [ ] `reclaim.enabled: true` is refused in v1.
  - Verify: `tests/retention/test_policy_profile.py::test_reclaim_enabled_refused`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/retention/test_policy_profile.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Assessor implementation (R3); candidate records (R4); pool inventory and pressure thresholds (deferred, D5); any reclaim.

## Related Docs

- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md`
- `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`

## Related GitHub Issues

One issue implements this task ("Implements SHARED_RETENTION_POLICY_PROFILE/DEFINE_RETENTION_POLICY_PROFILE"); parent hub is the shared retention policy profile contract issue.
TCD hint: Sonnet / medium; config schema, loader and validator; fresh_issue_agent, helper budget 0.
