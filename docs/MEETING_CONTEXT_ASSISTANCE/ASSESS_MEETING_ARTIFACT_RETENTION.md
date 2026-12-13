---
name: Assess Meeting Artifact Retention
description: Value assessment for raw audio, transcript, notes, context bundles and session state, each separately.
task_id: MCA-S11
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6711"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S5]
depends_on: [RECORD_MEETING_SESSION_LEDGER.md]
can_parallelize_with: [SURFACE_PRIVATE_SIDECAR_CARDS.md, ANSWER_DIRECT_MEETING_QUESTIONS.md, PROPOSE_POST_MEETING_NOTE.md]
---

# Assess Meeting Artifact Retention

## Purpose

Value assessment for raw audio, transcript, notes, context bundles and session state, each separately.

## What This Task Does

- Reuse the shared retention assessment capability; no meeting-specific retention capability or timer. Assess each artifact class on its own.
- v1 assesses and marks candidates only (D5); nothing is deleted.
- An artifact of an open session is never a candidate until the session is finalized.

## Concretely

Raw audio with a good transcript gets a lower-value assessment than an unrecoverable recording; neither is deleted.

## Why This Matters

Invariant: a session's artifacts are not reclaimable until the session is finalized and notice is cleared.

## Acceptance Criteria

- [ ] Each artifact class receives its own assessment record.
  - Verify: `tests/retention/test_meeting_assessment.py::test_separate_assessment_per_class`
- [ ] Missing or low-confidence evidence does not produce a deletion candidate.
  - Verify: `tests/retention/test_meeting_assessment.py::test_low_confidence_not_candidate`
- [ ] A hold excludes an artifact from candidacy.
  - Verify: `tests/retention/test_meeting_assessment.py::test_hold_excludes`
- [ ] A session's artifacts are not candidates while the session is open.
  - Verify: `tests/retention/test_meeting_assessment.py::test_open_session_not_candidate`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/retention/test_meeting_assessment.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Deletion and reclaim (not filed in v1, D5); defining the shared retention profile itself (R0).

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/ASSESS_MEETING_ARTIFACT_RETENTION"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Opus / high; consumes the shared retention profile; fresh_issue_agent, helper budget 0.
