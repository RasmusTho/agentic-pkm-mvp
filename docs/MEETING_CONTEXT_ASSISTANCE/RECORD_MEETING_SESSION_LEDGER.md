---
name: Record Meeting Session Ledger
description: Desktop meeting audio is recorded in the same session/segment ledger as iPad capture, so there is one source of truth for what the hub durably holds.
task_id: MCA-S5
github_issue: "https://github.com/RasmusTho/agentic-pkm-mvp/issues/6704"
source_anchor: docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Capability reuse and ownership
parent_capability: Meeting Context Assistance
prerequisites: []
depends_on: []
can_parallelize_with: [CAPTURE_DESKTOP_AUDIO_SESSION.md, STREAM_LOCAL_ASR_SEGMENTS.md]
---

# Record Meeting Session Ledger

## Purpose

Desktop meeting audio is recorded in the same session/segment ledger as iPad capture, so there is one source of truth for what the hub durably holds.

## What This Task Does

- Extend the delivered CDLM session/segment ledger (#4385; `app/heimdal/meeting_ledger.py`) so a desktop capture is a second ingress source (D1: no separate ledger).
- Desktop segments enter only through the admission receipt seam (`app/heimdal/media_ingress.py`), never directly into the ledger.
- Record gaps explicitly. A pause or resume stays in the same session; sessions never re-open. Define the close rule for an abandoned (crashed) desktop session. Keep ledger rows consistent with the admission raw-store erasure rules.

## Concretely

A desktop session with segments 0,1,3 reports missing sequence 2 in the gap report; closing it declares a final count of 4.

## Why This Matters

Invariant: no card cites a gap as if it were transcribed; the gap must be visible in the ledger first.

## Acceptance Criteria

- [ ] Desktop segments are admitted only through the receipt seam.
  - Verify: `tests/meeting/test_session_ledger.py::test_desktop_segments_admitted_via_receipt_seam`
- [ ] A paused, resumed, or dropped capture leaves a visible gap in the same session.
  - Verify: `tests/meeting/test_session_ledger.py::test_pause_resume_same_session_gap`
  - Verify: `tests/meeting/test_session_ledger.py::test_gap_recorded_on_drop`
- [ ] An abandoned desktop session has a defined close rule: who may close it and how the final segment count is declared.
  - Verify: `tests/meeting/test_session_ledger.py::test_abandoned_session_close_rule`
- [ ] Retention erasure of raw audio never leaves ledger rows pointing at erased evidence.
  - Verify: `tests/meeting/test_session_ledger.py::test_retention_erasure_keeps_ledger_consistent`
- [ ] The final transcript links to its audio artifact.
  - Verify: `tests/meeting/test_session_ledger.py::test_transcript_links_audio_provenance`
- [ ] The ledger holds no canonical transcript text in runtime projections.
  - Verify: `tests/meeting/test_session_ledger.py::test_projection_not_canonical`

## How to Verify (Pre-Merge)

- PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p pytest_asyncio.plugin -q tests/meeting/test_session_ledger.py tests/heimdal/test_meeting_session_ledger.py
- `ruff check app tests`
- CI: required checks green on the head SHA.

## Out of Scope

- ASR (S4) and capture (S3) themselves; retention assessment (S11); any change to the iPad contract.

## Related Docs

- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing`

## Related GitHub Issues

One issue implements this task ("Implements MEETING_CONTEXT_ASSISTANCE/RECORD_MEETING_SESSION_LEDGER"); parent validation hub is the Meeting Context Assistance feature issue.
TCD hint: Opus / high; extends a delivered ledger and touches the admission seam; fresh_issue_agent, helper budget 0.
