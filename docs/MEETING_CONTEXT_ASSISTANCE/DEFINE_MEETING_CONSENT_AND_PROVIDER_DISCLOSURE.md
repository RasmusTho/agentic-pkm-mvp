---
name: Define Meeting Consent And Provider Disclosure
description: Capture must not start without an acknowledged participant notice, and a disclosure must be shown if a remote provider is ever configured.
task_id: MCA-S2
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6702"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: []
depends_on: []
can_parallelize_with: [DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS.md, RESOLVE_PARTICIPANT_CONTEXT.md]
---

# Define Meeting Consent And Provider Disclosure

## Purpose

Capture must not start without an acknowledged participant notice, and a disclosure must be shown if a remote provider is ever configured.

## What This Task Does

- A start-gate policy check in Governance: explicit user start, notice shown and acknowledged, and (only if a remote provider is configured) a provider disclosure shown. v1 is local-only (D2), so the disclosure branch exists but is not reachable by default.
- The approved notice text (D3) ships as the default notice. SV: "Det här mötet spelas in och transkriberas lokalt på min dator för att skapa anteckningar. Inget skickas till externa tjänster. Jag ansvarar för att deltagarna har informerats." EN: "This meeting is recorded and transcribed locally on my computer to create notes. Nothing is sent to external services. I am responsible for having informed the participants."
- An acknowledgement receipt is persisted per session. The gate is a function S3's start command will call; this slice also provides the start-command seam the gate is invoked from.

## Concretely

Starting a session without acknowledging the notice returns a refusal and no capture state change.

## Why This Matters

Invariant: no audio is captured without an acknowledged notice.

## Acceptance Criteria

- [ ] Capture start is refused when the notice was not acknowledged.
  - Verify: `tests/governance/test_meeting_capture_start_gate.py::test_start_refused_without_notice`
- [ ] A configured remote provider requires its disclosure before start.
  - Verify: `tests/governance/test_meeting_capture_start_gate.py::test_remote_provider_requires_disclosure`
- [ ] The gate is invoked from the production start path.
  - Verify: `tests/governance/test_meeting_capture_start_gate.py::test_gate_invoked_from_start_command`
- [ ] An acknowledgement receipt is stored with the session.
  - Verify: `tests/governance/test_meeting_capture_start_gate.py::test_ack_receipt_persisted`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/governance/test_meeting_capture_start_gate.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- The audio adapter itself (S3); remote provider integration; legal review of the text.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; policy check wired into a start path; fresh_issue_agent, helper budget 0.
