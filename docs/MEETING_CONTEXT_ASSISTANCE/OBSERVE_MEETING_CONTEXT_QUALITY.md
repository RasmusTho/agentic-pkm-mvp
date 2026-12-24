---
name: Observe Meeting Context Quality
description: Measure latency, freshness, identity uncertainty, card use and fallback without logging transcript content.
task_id: MCA-S7
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6707"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S0, MCA-S5]
depends_on: [DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS.md, RECORD_MEETING_SESSION_LEDGER.md]
can_parallelize_with: [ASSEMBLE_MEETING_CONTEXT_BUNDLE.md]
---

# Observe Meeting Context Quality

## Purpose

Measure latency, freshness, identity uncertainty, card use and fallback without logging transcript content.

## What This Task Does

- Metrics and receipts recorded against the S0 limits. Operational metadata only; no full transcript text in logs by default.
- Fallback events are counted when a provider or capability is unavailable.

## Concretely

A card emitted 25 s after its utterance is recorded as a miss against the 20 s limit.

## Why This Matters

Stale and withheld outcomes can only be enforced if misses are measured.

## Acceptance Criteria

- [ ] Latency and freshness are recorded against the S0 limits.
  - Verify: `tests/observability/test_meeting_latency_metrics.py::test_latency_recorded`
- [ ] Logs contain no transcript text by default.
  - Verify: `tests/observability/test_meeting_latency_metrics.py::test_no_transcript_in_logs`
- [ ] Fallback events are counted when a capability is unavailable.
  - Verify: `tests/observability/test_meeting_latency_metrics.py::test_fallback_counted`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/observability/test_meeting_latency_metrics.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Dashboards; alerting; any transcript logging.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/OBSERVE_MEETING_CONTEXT_QUALITY"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / medium; metrics against S0 limits; fresh_issue_agent, helper budget 0.
