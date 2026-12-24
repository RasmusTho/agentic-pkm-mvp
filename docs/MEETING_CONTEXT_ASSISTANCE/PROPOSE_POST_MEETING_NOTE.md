---
name: Propose Post Meeting Note
description: A transcript-linked note proposal, reviewed by the user before any write.
task_id: MCA-S10
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6710"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S2, MCA-S5, MCA-S6]
depends_on: [DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE.md, RECORD_MEETING_SESSION_LEDGER.md, ASSEMBLE_MEETING_CONTEXT_BUNDLE.md]
can_parallelize_with: [SURFACE_PRIVATE_SIDECAR_CARDS.md, ANSWER_DIRECT_MEETING_QUESTIONS.md]
---

# Propose Post Meeting Note

## Purpose

A transcript-linked note proposal, reviewed by the user before any write.

## What This Task Does

- Reuse the existing note-patch/proposal and governed APPLY contracts; no direct write. Commitments stay on their own artifact contract.
- A proposal links to transcript spans and carries the consent state from S2.

## Concretely

After the meeting a proposal with span links is shown; accepting it runs APPLY and records a receipt; a WriteGuard-blocked APPLY leaves the proposal intact.

## Why This Matters

Invariant: a meeting note is durable only after governed APPLY.

## Acceptance Criteria

- [ ] A proposal alone does not change the vault.
  - Verify: `tests/meeting/test_note_proposal.py::test_proposal_no_direct_write`
- [ ] Applying a proposal goes through the existing governed APPLY path with its receipt.
  - Verify: `tests/meeting/test_note_proposal.py::test_apply_uses_governed_path`
- [ ] A proposal links to transcript spans.
  - Verify: `tests/meeting/test_note_proposal.py::test_proposal_links_transcript`
- [ ] A blocked APPLY leaves a proposal, not a partial note.
  - Verify: `tests/meeting/test_note_proposal.py::test_blocked_apply_keeps_proposal`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/meeting/test_note_proposal.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Automatic durable note writes; commitment creation; a new write path.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/PROPOSE_POST_MEETING_NOTE"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; reuses note-patch and APPLY contracts; fresh_issue_agent, helper budget 0.
