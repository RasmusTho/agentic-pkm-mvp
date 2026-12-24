---
name: Surface Retention Candidates
description: Make candidate marks visible: a read-only list with rationale, so the owner can judge assessment quality before deletion is ever enabled.
task_id: R0-5
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6718"
source_anchor: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment
parent_capability: Shared Retention Policy Profile
prerequisites: [R0-4]
depends_on: [RECORD_RETENTION_CANDIDATES_AND_HOLDS.md]
can_parallelize_with: []
---

# Surface Retention Candidates

## Purpose

Make candidate marks visible: a read-only list with rationale, so the owner can judge assessment quality before deletion is ever enabled.

## What This Task Does

- A read-only list of candidates with class, band, confidence and rationale, hosted on the Companion UI shell (engineering default; no new interaction surface).
- No Keep or Hold actions in this view (owner decision: read-only list).

## Concretely

The shell shows a table of candidates with a rationale column and no action buttons.

## Why This Matters

Without visibility the owner cannot judge assessment quality before radering is ever introduced.

## Acceptance Criteria

- [ ] The list shows each candidate with class, band, confidence and rationale.
  - Verify: `tests/surfaces/test_retention_candidates_view.py::test_lists_candidates_with_rationale`
- [ ] The view exposes no write, Keep, Hold or delete action.
  - Verify: `tests/surfaces/test_retention_candidates_view.py::test_view_is_read_only`
- [ ] A held or non-fresh artifact is not listed as a candidate.
  - Verify: `tests/surfaces/test_retention_candidates_view.py::test_held_and_stale_not_listed`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/surfaces/test_retention_candidates_view.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Keep/Hold actions; notices and digests; any deletion.

## Related Docs

- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md`
- `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`

## Related GitHub Issues

One issue implements this task ("Implements SHARED_RETENTION_POLICY_PROFILE/SURFACE_RETENTION_CANDIDATES"); parent hub is the shared retention policy profile contract issue.
TCD hint: Sonnet / medium; read-only list on an existing surface; fresh_issue_agent, helper budget 0.
