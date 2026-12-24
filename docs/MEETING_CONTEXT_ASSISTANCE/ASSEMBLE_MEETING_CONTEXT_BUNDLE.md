---
name: Assemble Meeting Context Bundle
description: Build inspectable context bundles as meaningful turns arrive, with meeting scope and freshness.
task_id: MCA-S6
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6706"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S0, MCA-S1, MCA-S5]
depends_on: [DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS.md, RESOLVE_PARTICIPANT_CONTEXT.md, RECORD_MEETING_SESSION_LEDGER.md]
can_parallelize_with: [OBSERVE_MEETING_CONTEXT_QUALITY.md]
---

# Assemble Meeting Context Bundle

## Purpose

Build inspectable context bundles as meaningful turns arrive, with meeting scope and freshness.

## What This Task Does

- A meeting profile over existing retrieval and context-building capabilities (no new `assemble_meeting_context` capability, per the spec's capability table). Profile inputs: participants (S1), agenda, recent turns.
- Bundles carry included and excluded items with reasons, freshness, `may_write=false` and `stale_after` (S0 bounds).

## Concretely

A bundle built at T with stale_after T+60 s is inspectable at T+90 s but carries no current authority.

## Why This Matters

Invariant: expired bundles are inspectable, not authoritative.

## Acceptance Criteria

- [ ] Every bundle has `may_write=false`.
  - Verify: `tests/context/test_meeting_bundle_authority.py::test_may_write_false`
- [ ] Excluded items carry a reason.
  - Verify: `tests/context/test_meeting_bundle_authority.py::test_exclusions_have_reasons`
- [ ] A bundle past `stale_after` does not carry current authority.
  - Verify: `tests/context/test_meeting_bundle_authority.py::test_expired_bundle_no_authority`
- [ ] The bundle is produced from the production retrieval call path, not a stub.
  - Verify: `tests/context/test_meeting_bundle_authority.py::test_bundle_built_from_production_retrieval`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/context/test_meeting_bundle_authority.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Cards and surfaces (S8); answering questions (S9); new retrieval capabilities.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/ASSEMBLE_MEETING_CONTEXT_BUNDLE"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; profile over existing retrieval, enforcement ACs; fresh_issue_agent, helper budget 0.
