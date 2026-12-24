---
name: Answer Direct Meeting Questions
description: The user asks a direct question during the meeting and gets a sourced, read-only answer.
task_id: MCA-S9
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6709"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S6, MCA-S8]
depends_on: [ASSEMBLE_MEETING_CONTEXT_BUNDLE.md, SURFACE_PRIVATE_SIDECAR_CARDS.md]
can_parallelize_with: [PROPOSE_POST_MEETING_NOTE.md]
---

# Answer Direct Meeting Questions

## Purpose

The user asks a direct question during the meeting and gets a sourced, read-only answer.

## What This Task Does

- Compose retrieval, resurfacing and citation-checking under meeting orchestration; answers appear on the S8 surfaces.
- An answer without a usable source is marked unsupported; unavailable retrieval withholds the answer.

## Concretely

Asked "what did we decide about Orion last week?" with no matching source returns an unsupported marker, not a guess.

## Why This Matters

A confident unsourced answer in a live meeting is the main trust risk.

## Acceptance Criteria

- [ ] An answer without a usable source is marked unsupported.
  - Verify: `tests/meeting/test_direct_question.py::test_unsourced_answer_marked`
- [ ] An answer produces no write.
  - Verify: `tests/meeting/test_direct_question.py::test_answer_no_write`
- [ ] An answer is withheld when retrieval is unavailable.
  - Verify: `tests/meeting/test_direct_question.py::test_unavailable_retrieval_withholds`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/meeting/test_direct_question.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- A standalone meeting-turn capability (only if later scenarios justify one); note proposals (S10).

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/ANSWER_DIRECT_MEETING_QUESTIONS"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; composition of existing capabilities; fresh_issue_agent, helper budget 0.
