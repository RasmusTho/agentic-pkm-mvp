---
name: Stream Local Asr Segments
description: Time-aligned transcript segments from local ASR, with speaker attribution that can be unknown.
task_id: MCA-S4
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6703"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: []
depends_on: []
can_parallelize_with: [CAPTURE_DESKTOP_AUDIO_SESSION.md, RECORD_MEETING_SESSION_LEDGER.md]
---

# Stream Local Asr Segments

## Purpose

Time-aligned transcript segments from local ASR, with speaker attribution that can be unknown.

## What This Task Does

- A local streaming ASR adapter in Integration Fabric. Output segments carry start and end time, confidence and an optional speaker label.
- Fixture-driven first: recorded audio fixtures prove behavior before any live input. Live audio comes from S3.
- Partial streaming text is provisional and never stored as the final transcript.

## Concretely

Replaying a recorded fixture emits ordered segments with start/end, confidence and speaker `unknown` where unattributed.

## Why This Matters

Downstream cards cite transcript spans; unordered or defaulted-speaker segments would make citations wrong.

## Acceptance Criteria

- [ ] Segments are time-aligned and monotonically ordered.
  - Verify: `tests/integration/test_streaming_asr_segments.py::test_segments_time_aligned`
- [ ] An unknown speaker is preserved as unknown, not defaulted.
  - Verify: `tests/integration/test_streaming_asr_segments.py::test_unknown_speaker_preserved`
- [ ] Partial text is marked provisional and never stored as the final transcript.
  - Verify: `tests/integration/test_streaming_asr_segments.py::test_partial_not_finalized`
- [ ] Remote ASR is not reachable unless configured.
  - Verify: `tests/integration/test_streaming_asr_segments.py::test_remote_asr_disabled_by_default`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/integration/test_streaming_asr_segments.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- Live capture (S3); ledger recording (S5); diarization quality tuning; remote ASR.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/STREAM_LOCAL_ASR_SEGMENTS"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Sonnet / high; adapter plus fixture tests; fresh_issue_agent, helper budget 0.
