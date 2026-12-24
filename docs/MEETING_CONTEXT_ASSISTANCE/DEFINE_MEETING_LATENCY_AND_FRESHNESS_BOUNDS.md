---
name: Define Meeting Latency And Freshness Bounds
description: The spec makes measurable latency and freshness limits a precondition for runtime work. Without them, stale and withheld cannot be implemented.
task_id: MCA-S0
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6700"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: []
depends_on: []
can_parallelize_with: [RESOLVE_PARTICIPANT_CONTEXT.md, DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE.md]
---

# Define Meeting Latency And Freshness Bounds

## Purpose

The spec makes measurable latency and freshness limits a precondition for runtime work. Without them, stale and withheld cannot be implemented.

## What This Task Does

- Write the owner-set limits from decision D4 into a new `## Latency and freshness bounds` section of `docs/MEETING_CONTEXT_ASSISTANCE/README.md`: card within 20 s of the triggering utterance, context refresh every 120 s, a card is withheld or marked stale 60 s after the discussion moved on.
- For each limit name its measurement source (the signal S7 will record) and the defined outcome when it is missed: stale or withheld, never live.
- Docs only. No runtime change.

## Concretely

After this task the README states, for example: card latency <= 20 s, context refresh interval 120 s, stale after 60 s; each with its measurement source.

## Why This Matters

Without numeric bounds nothing can be marked stale or measured, and later slices would invent their own numbers.

## Acceptance Criteria

- [ ] The README carries the three limits with their numeric values, marked owner-set.
  - Verify: diff of `docs/MEETING_CONTEXT_ASSISTANCE/README.md` adds a `Latency and freshness bounds` section with numeric values
- [ ] Each limit names its measurement source.
  - Verify: `Measurement source` present in `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- [ ] Outputs that miss a limit are defined as stale or withheld, not live.
  - Verify: `withheld` present in `docs/MEETING_CONTEXT_ASSISTANCE/README.md`

## How to Verify (Pre-Merge)

- `git diff -- docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `python3 scripts/validate_source_anchors.py`
- CI: required checks green on the head SHA.

## Out of Scope

- Any metric implementation (S7); any card, bundle or surface behavior (S6, S8); changing the numeric values.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / medium; docs-only, numbers already decided (D4); inline_deterministic helper budget 0.
