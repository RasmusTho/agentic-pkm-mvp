---
name: Resolve Participant Context
description: Resolve the participants and project references the user typed at meeting start to vault entities, read-only, with explicit uncertainty.
task_id: MCA-S1
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6701"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: []
depends_on: []
can_parallelize_with: [DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS.md, DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE.md]
---

# Resolve Participant Context

## Purpose

Resolve the participants and project references the user typed at meeting start to vault entities, read-only, with explicit uncertainty.

## What This Task Does

- New read-only capability `resolve_meeting_context`, specified per `docs/CAPABILITY_CONTRACT_MODEL.md` (contract written in this slice) and implemented in the Capability subsystem.
- Input is the meeting description and participant names typed by the user at start (D7); no calendar provider. Output is resolved, ambiguous, or unresolved per reference, each with confidence and source references.
- It never states a guess as fact and has no vault write path.

## Concretely

Input `{participants:['Anna','Anna Berg'], project:'Orion'}` returns Anna as `ambiguous` with candidates and confidences, Orion as `resolved` with a source reference.

## Why This Matters

A wrong identity shown as fact in a live meeting card is worse than no card.

## Acceptance Criteria

- [ ] Ambiguous matches return `ambiguous`, not a single chosen entity.
  - Verify: `tests/capabilities/test_resolve_meeting_context.py::test_ambiguous_match_is_not_resolved`
- [ ] An unknown attendee returns `unresolved` with no invented entity.
  - Verify: `tests/capabilities/test_resolve_meeting_context.py::test_unknown_attendee_unresolved`
- [ ] The capability exposes no vault write path from its production call site.
  - Verify: `tests/capabilities/test_resolve_meeting_context.py::test_no_write_dependency_at_call_site`
- [ ] The capability contract is registered in the capability model.
  - Verify: diff of `docs/CAPABILITY_CONTRACT_MODEL.md` adds the `resolve_meeting_context` contract entry

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/capabilities/test_resolve_meeting_context.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Calendar or email lookup; entity creation or merge; any write; context assembly (S6).

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/RESOLVE_PARTICIPANT_CONTEXT"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; new capability contract plus read-only implementation; fresh_issue_agent, helper budget 0.
