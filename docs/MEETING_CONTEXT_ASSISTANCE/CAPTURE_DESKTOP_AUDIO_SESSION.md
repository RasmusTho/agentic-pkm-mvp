---
name: Capture Desktop Audio Session
description: Local desktop audio capture with explicit start, visible active state, and pause/stop.
task_id: MCA-S3
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6705"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: [MCA-S2]
depends_on: [DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE.md]
can_parallelize_with: [STREAM_LOCAL_ASR_SEGMENTS.md]
---

# Capture Desktop Audio Session

## Purpose

Local desktop audio capture with explicit start, visible active state, and pause/stop.

## What This Task Does

- An Integration Fabric desktop audio adapter controlled by Agent/Orchestration session state. The start command calls the S2 gate.
- Pause and stop are reachable from the UI. The input source is visible. No speech output, no injection into the meeting.
- Capture failure is reported as not recording, never as active.

## Concretely

Start without acknowledgement is refused (S2); after start the surface shows active and the input device name; a device failure flips the state to not recording.

## Why This Matters

Users must always be able to tell whether they are being recorded.

## Acceptance Criteria

- [ ] Capture does not start without an explicit start command.
  - Verify: `tests/integration/test_desktop_audio_capture.py::test_no_capture_without_explicit_start`
- [ ] Pause and stop end capture and emit a state change.
  - Verify: `tests/integration/test_desktop_audio_capture.py::test_pause_stop_transitions`
- [ ] Active state and input source are exposed to the surface.
  - Verify: `tests/integration/test_desktop_audio_capture.py::test_active_state_exposed`
- [ ] Capture failure is reported as not recording, never as active.
  - Verify: `tests/integration/test_desktop_audio_capture.py::test_capture_failure_reports_not_recording`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/integration/test_desktop_audio_capture.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- ASR (S4); ledger (S5); any audio output into the meeting; mobile and room capture.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/CAPTURE_DESKTOP_AUDIO_SESSION"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Opus / high; OS audio capture and session control; fresh_issue_agent, helper budget 0.
