---
name: Surface Private Sidecar Cards
description: Quiet, private, source-linked cards during the meeting.
task_id: MCA-S8
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6708"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S0, MCA-S6, MCA-S7]
depends_on: [DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS.md, ASSEMBLE_MEETING_CONTEXT_BUNDLE.md, OBSERVE_MEETING_CONTEXT_QUALITY.md]
can_parallelize_with: [ANSWER_DIRECT_MEETING_QUESTIONS.md]
---

# Surface Private Sidecar Cards

## Purpose

Quiet, private, source-linked cards during the meeting.

## What This Task Does

- Sidecar hosted by both the Companion UI shell and an authorized Chat surface (D6); no new interaction surface. Every acceptance criterion holds on each host.
- Cards appear only with high confidence and relevance. Read-only. Stale cards are marked or withheld; no card cites a capture gap as if it were transcribed. Interpretation is labelled as interpretation.

## Concretely

A card whose bundle expired 5 s ago shows as stale on the shell and in Chat; a card over a gap is not shown.

## Why This Matters

Invariant: late cards never render as live.

## Acceptance Criteria

- [ ] A card past its freshness limit is withheld or marked stale on both hosts.
  - Verify: `tests/surfaces/test_sidecar_cards.py::test_stale_card_withheld`
- [ ] Cards are read-only: no write action is exposed on either host.
  - Verify: `tests/surfaces/test_sidecar_cards.py::test_cards_read_only`
- [ ] No audio or text is emitted to meeting participants.
  - Verify: `tests/surfaces/test_sidecar_cards.py::test_no_meeting_output`
- [ ] Each card shows its source link and interpretation marker.
  - Verify: `tests/surfaces/test_sidecar_cards.py::test_card_source_and_interpretation_marked`
- [ ] No card is shown for a span inside a capture gap.
  - Verify: `tests/surfaces/test_sidecar_cards.py::test_no_card_over_ledger_gap`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/surfaces/test_sidecar_cards.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Answering direct questions (S9); note proposals (S10); a new interaction surface.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/SURFACE_PRIVATE_SIDECAR_CARDS"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Opus / high; two surfaces, enforcement ACs; fresh_issue_agent, helper budget 0. Split into one issue per surface if one host proves larger..
