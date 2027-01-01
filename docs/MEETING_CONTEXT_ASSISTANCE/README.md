State: Target-state feature specification; planned, not shipped. Implementation filed under #6699.
Doc role: Feature specification
Authority: Owns the user-facing outcome, scope, flow, and subsystem composition for meeting context assistance. It is not itself a capability contract and does not claim that live capture, in-meeting context retrieval, or post-meeting note proposals are implemented.
Owner: Product / architecture; Agent/Orchestration owns feature composition, with subsystem responsibilities below.
Temporal class: strategic
Review cadence: event-driven
Source of truth: mixed
Last reviewed: 2026-12-10
Last verified against: docs/HUMAN-FLOWS.md, docs/HUMAN_FLOW_TO_RUNTIME_MAP.md, docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md, docs/MODULAR_ARCHITECTURE.md, docs/SYSTEM_BREAKDOWN_STRUCTURE.md, docs/CAPABILITY_CONTRACT_MODEL.md, docs/INTEGRATION_FABRIC_CONTRACT.md, docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md, docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md, docs/INTERACTION_SURFACES_AND_AUTHORITY/README.md

# Meeting Context Assistance

## Purpose

Meeting context assistance combines durable capture with in-the-moment cognitive support. It lets
the human stay present in a meeting while Yggdrasil transcribes the session, finds relevant context
in the vault, and presents concise, source-linked information privately. A meeting is not reduced
to a transcript or generic summary: its participants, project background, current discussion, and
the user's direct questions shape what context is retrieved and surfaced.

The human flow is anchored in `docs/HUMAN-FLOWS.md`; its user-outcome acceptance scenario is
`docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md` §13. This feature specification defines the target
system composition for that flow.

This document specifies a future user-facing feature composed from use-case flow(s), reusable
capabilities, integrations, and the eight existing subsystems. The feature crosses subsystem
boundaries; its components retain their subsystem owners. It changes no kernel authority boundary,
introduces no ninth subsystem, and makes no runtime claim.

## Scope

The first target covers:

- live desktop meetings and ad hoc desktop audio sessions;
- context from the existing vault and meeting metadata such as attendee identities, agenda, and
  calendar description;
- local-first audio capture, transcription, retrieval, and reasoning;
- optional remote ASR, LLM, or calendar providers only when explicitly configured and disclosed;
- a quiet, private sidecar that surfaces only relevant, high-confidence cards and answers direct
  questions from the user;
- a source-linked post-meeting note proposal that the human reviews before durable writeback.

The first target excludes mobile or in-person capture, prerecorded-meeting imports, email, CRM, and
general web search. The assistant does not speak to the meeting or expose its private sidecar to
other participants.

## Human flow

1. **Prepare.** The system receives meeting metadata from a configured calendar source or a local
   meeting description. It resolves attendee and project references against the existing vault.
   Ambiguous or unsupported identity matches remain unresolved; the system does not state a guess
   as fact.
2. **Start and control capture.** The user starts the session from the Companion shell, or on the
   user's own Mac with the window or a hotkey. On the Mac a Teams meeting can also start it, and stop
   it when the meeting ends: the user's standing choice in a setting they can turn off (owner decision
   2026-12-09, #6772). The Mac records its microphone and system audio and sends them to the user's
   own hub. The active capture state stays visible, on the Mac as a small floating pill, and the user
   can pause or stop at any time; a stop is never followed by an automatic restart while the call
   still uses the microphone. The configured participant
   notice and provider-disclosure rules are shown before the first capture on a device and
   acknowledged once per device (owner decision 2026-12-09, #6772); a changed notice text is shown
   again. Title and agenda are optional and editable during and after the meeting.
3. **Transcribe.** Local ASR produces time-aligned transcript segments. Speaker attribution carries
   confidence and may remain unknown. Audio, transcript, temporary stream state, and later notes
   remain distinct artifacts with explicit provenance links.
4. **Build meeting context.** As meaningful turns arrive, the orchestrator requests a scoped,
   inspectable context bundle from retrieval and context-assembly capabilities. The bundle records
   the meeting scope, included and excluded material, why each item was selected, freshness,
   authority flags, provenance, and expiry as required by
   `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`.
5. **Assist privately.** The sidecar shows short, source-linked cards when the evidence is relevant
   and confidence is sufficient. The user can ask a direct question at any time. A card that arrives
   after its discussion has moved on is marked stale or withheld rather than shown as live guidance.
6. **Review after the meeting.** The system may propose a transcript-linked note, decisions, and
   commitments. They remain proposals until the user reviews them and any write passes through the
   existing governed APPLY path. The durable note links to the transcript and supporting context;
   it does not replace them.
7. **Apply retention policy.** Audio, transcript, note, context bundle, session state, and derived
   projections each receive a separate value assessment under
   `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`. A low score can mark an artifact as a
   deletion candidate; it remains until storage pressure requires space and the configured notice,
   hold, and authority checks pass. The retention agent tracks the estimated reclaimable space by
   storage pool.

## Surface and interaction rules

- The in-meeting sidecar is a private mode hosted by the existing Companion UI shell and an
  authorized Chat surface. It is not a fourth canonical interaction surface and does not acquire
  independent authority.
- The live experience is quiet and non-interruptive. It does not speak or inject content into the
  meeting. Only relevant, high-confidence cards appear without a direct question.
- Capture has an explicit user start or the user's own Teams auto-start setting, visible active
  state, and pause/stop controls. Participant
  notice and any configured remote-provider disclosure are prerequisites to starting capture: the
  device must hold an acknowledgement of the current notice text.
- In-meeting cards and answers are read-only. The post-meeting note is a proposal. Neither an agent
  nor a capability writes directly to the durable surface.
- Context is presented with source links and enough explanation to inspect why it was surfaced.
  Model-generated interpretation is marked as interpretation, not as source fact.

## Subsystem ownership

The feature is an emergent composition across the eight existing subsystems in
`docs/MODULAR_ARCHITECTURE.md`. The longer-horizon subsystem decomposition and change-impact model
remain in `docs/SYSTEM_BREAKDOWN_STRUCTURE.md`:

| Subsystem | Responsibility in this feature |
| --- | --- |
| Human Surface | Hosts the private sidecar, start/pause/stop controls, direct questions, corrections, and note review. |
| Knowledge & Artifact | Owns durable meeting artifacts, source links, artifact classification, and retention semantics. |
| Runtime Projection | Stores transient session projections and rebuildable transcript indexes, context projections, and search projections. It does not own unique captured audio or the canonical finalized transcript. |
| Capability | Provides reusable identity resolution, retrieval/context assembly, turn synthesis, citation, and note-proposal functions. The shared retention contract also places reusable AI-assisted value assessment in this subsystem. |
| Agent / Orchestration | Coordinates the meeting session, decides when to invoke capabilities, handles timing and state, and returns bounded results to the surface. This is the feature-composition owner. It also owns the scheduled retention-agent workflow, not the assessment meaning or deletion authority. |
| Governance / Authority | Admits meeting scope and provider use, governs proposals and deletion, and requires policy checks and receipts for durable effects. |
| Integration Fabric | Adapts desktop audio inputs, local or configured remote ASR/LLM providers, configured calendar metadata, and storage inventory/tier operations. It provides access, transport, inference, physical measurements, and governed copy movement; it does not own canonical artifact identity or decide meaning. |
| Observability / Fitness | Measures capture and transcript quality, identity-resolution uncertainty, context latency and freshness, fallback behavior, card use, storage pressure, candidate inventory, estimated versus actual reclaimed space, and GC outcomes without logging full transcript content by default. |

Knowledge & Artifact remains the semantic owner of what is retained. Governance / Authority owns
admissibility and destructive-effect control. Agent / Orchestration does not absorb either role.

## Capability reuse and ownership

The feature is not a capability. It composes capabilities whose primary owner is the Capability
subsystem, while the other subsystems retain their own responsibilities. The standard contract
shape is defined in `docs/CAPABILITY_CONTRACT_MODEL.md`; this feature spec does not duplicate those
contracts.

| Meeting function | Owner and treatment |
| --- | --- |
| Resolve participants and project references | Meeting-specific read-only capability `resolve_meeting_context`, owned by the Capability subsystem (implemented by #6701). It returns confidence, source references, and explicit unresolved/ambiguous results; see `:: resolve_meeting_context capability contract`. |
| Retrieve and assemble project context | Reuse Retrieval, Context building, and the context-bundle contract. Meeting-specific scope, freshness, and transcript cues are a profile over those capabilities; do not create a duplicate `assemble_meeting_context` capability. |
| Answer questions and surface timely cards | Compose retrieval, resurfacing, synthesis/review, and citation-checking capabilities under meeting-session orchestration. Create a standalone meeting-turn capability only if later scenarios establish an independently reusable contract. |
| Capture, transcribe, and read calendar metadata | Integration Fabric adapters for desktop audio, ASR, and configured calendar providers. These are integrations, not cognitive capabilities; session control belongs to Agent / Orchestration and visible controls to Human Surface. |
| Propose notes, decisions, and commitments | Reuse the existing note-patch/proposal and governed APPLY contracts. Keep commitment creation tied to its own artifact and authority contracts; do not create a catch-all `propose_meeting_artifacts` capability. |
| Assess and reclaim meeting artifacts | Reuse the shared retention assessment and pressure-triggered cleanup defined in `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`; do not create a meeting-only retention capability or timer. |

Before implementation issues are created, any genuinely new capability must name its primary
subsystem owner, answer the standard capability contract, and show how it fits the existing
capability set. Logs contain operational metadata rather than full transcript text by default; any
change to that privacy posture requires an explicit contract update.

### resolve_meeting_context capability contract

The thirteen fields required by `docs/CAPABILITY_CONTRACT_MODEL.md :: Standard capability contract shape`:

- **Name**: `resolve_meeting_context`.
- **Subsystem owner**: Capability. Collaborators: Knowledge / Mimer owns the entity register notes it
  reads (`app/heimdal/entity_register.py`); Agent / Orchestration owns the meeting session that calls it.
- **Purpose**: turn the names and project the user typed at meeting start into vault identities
  without ever presenting a guess as a fact, so a live card never shows the wrong person.
- **Inputs**: `MeetingContextRequest` with `participants` (sequence of typed names), optional
  `project` (typed name), and `description` (free text, accepted but not mined in v1); plus the vault
  root and the register directory (default `_heimdal/register`).
- **Outputs**: `MeetingContextResolution` with one `ReferenceResolution` per non-empty typed
  reference (`surface_form`, `role` participant/project, `state`, `confidence`, ranked `candidates`
  with `entity_id`, `label`, `kind`, `match` exact/partial, `confidence`, and a `source` naming the
  register note path), plus `register_status` (`ok`, `partial`, `missing`) and `skipped_note_count`.
  `resolved` requires exactly one exact label/alias match of the expected kind (person for
  participants, project for the project); one partial match or several candidates give `ambiguous`
  with no chosen entity; no candidate gives `unresolved` with no invented entity. Merged entities
  are never candidates. Confidence: exact canonical 1.0, exact provisional 0.6, partial canonical
  0.5, partial provisional 0.3, unresolved 0.0.
- **Allowed callers**: meeting-session orchestration and any interaction surface hosting the sidecar.
- **Authority class**: read-only.
- **Side effects**: none. Unlike `EntityRegister.resolve`, it never mints a provisional entity.
- **Provenance requirements**: capability name and version on every result; each candidate carries
  its entity id and register-note path.
- **Deterministic fallback**: fully local and deterministic, with no model or network call. A
  missing register returns every reference `unresolved` with status `missing`; a malformed note is
  skipped and counted (`partial`) without hiding healthy entities.
- **Observability**: one log record per call with reference counts per state, register status,
  skipped-note count, and latency; never names, labels, entity ids, or meeting text.
- **Maturity**: Active (`app/meeting_context/resolve_context.py`, #6701).
- **Replacement strategy**: a successor (for example, fuzzy or calendar-assisted matching) keeps the
  three-state result and the read-only call site; callers depend only on the result types.

## Artifact and authority boundaries

| Artifact | Role | Authority and linkage |
| --- | --- | --- |
| Raw audio | Unique captured source artifact | The retained recording is a managed source artifact with provenance and retention assessment; it is not a rebuildable runtime projection. A usable transcript and its quality inform whether the recording remains valuable for verification. A low score can make audio a deletion candidate, but storage pressure and the configured notice/hold/authority checks govern copy removal. |
| Transcript | Finalized, time-aligned, source-derived artifact | Links to the audio and meeting metadata; transcription errors and uncertain speaker labels remain inspectable. Partial streaming text, transcript search indexes, and context projections are separate disposable or rebuildable runtime projections. |
| Context bundle | Bridge / assembly artifact | Carries selected and excluded context, scope, provenance, freshness, authority flags, and expiry; never becomes memory by itself. |
| Meeting note after approval | Human-canonical knowledge artifact | Accepted through governed writeback; links to transcript spans and source notes. |
| Live session state and indexes | Orchestration state plus runtime projection | Agent / Orchestration owns the session flow; Runtime Projection may store transient session state and rebuildable indexes. These do not replace unique captured audio or the canonical finalized transcript. |
| Note proposal and cards | Proposal or read-only output | Carry evidence and confidence; do not silently mutate durable artifacts. |

Retention and physical hot/cold placement do not change an artifact's semantic class or its
lifecycle state. The shared retention contract governs those physical decisions.

## Local-first operation, privacy, and degradation

- Local capture, ASR, vault retrieval, and local reasoning are the default path. Remote providers
  run only when explicitly configured; the user sees which data will be sent before the session
  starts.
- Calendar access is limited to configured meeting metadata. Existing vault artifacts are the only
  knowledge source for the first target. Email, CRM, and web data are out of scope.
- If a remote provider is unavailable, continue with local capabilities where available and report
  the reduced capability. If local ASR or capture is unavailable, show that recording/transcription
  is not active; do not imply otherwise.
- If retrieval, identity resolution, or model reasoning is unavailable, capture may continue while
  context cards are withheld or marked unavailable. Never show stale delayed output as real-time
  advice.
- Unknown speaker identity, incomplete transcript spans, and conflicting sources remain explicit.
  An uncertain assessment does not silently become a confident fact.
- Live cards and meeting context must meet the [latency and freshness bounds](#latency-and-freshness-bounds).

## Latency and freshness bounds

The owner set these v1 limits in decision D4. Observability / Fitness records the timing signals
in #6707 as operational metadata without transcript text.

| Limit | Measurement source | Outcome when missed |
| --- | --- | --- |
| A card is available in the private sidecar within 20 seconds of the triggering utterance. | Elapsed time from the end of the triggering utterance in the time-aligned transcript to the card's first availability in the sidecar. | Mark a late card stale or withhold it. |
| Refresh meeting context at least every 120 seconds during live assistance. | Elapsed time since the last successful context bundle assembly or refresh. | Cards that depend on overdue context are stale or withheld until context is refreshed. |
| A card becomes stale or is withheld 60 seconds after the discussion moves on from its topic. | Elapsed time since the meeting orchestrator recorded that the discussion moved on from the card's topic. | At 60 seconds, mark the card stale or withhold it, including cards already visible. |

A card that misses any applicable limit is never presented as live guidance.

## Dependencies and sequencing

The roadmap sequences the shared retention contract before this feature. The context-bundle
contract and production ContextBundle route are shipped foundations; meeting-specific refresh and
low-latency routing remain future work. Runtime work also depends on:

- a local-first live desktop audio capture and streaming ASR path;
- participant/project resolution against configured meeting metadata and vault references;
- measurable freshness and latency bounds for meeting-specific context refresh and card delivery;
- a private sidecar hosted within an existing interaction-surface authority model;
- policy-governed artifact retention and deletion receipts.

The work remains spec-first until each slice ships. Implementation work is filed and tracked on the
parent validation issue #6699. Owner decisions
for v1 (2026-12-03): local-only; CDLM ledger extended for desktop; relaxed latency profile; assess-only
retention (no deletion); sidecar on both the Companion shell and Chat; user-typed meeting metadata.

Implementation tasks (one task file per slice in this directory):

- #6700 `DEFINE_MEETING_LATENCY_AND_FRESHNESS_BOUNDS` (specified above)
- #6701 `RESOLVE_PARTICIPANT_CONTEXT` (read-only capability implemented; see contract below)
- #6702 `DEFINE_MEETING_CONSENT_AND_PROVIDER_DISCLOSURE` (start gate in `app/governance/meeting_capture_gate.py`, invoked by the desktop start command `app/heimdal/desktop_capture_start.py`; acknowledgement receipts in the vault via `app/receipts/meeting_consent_receipts.py`)
- #6703 `STREAM_LOCAL_ASR_SEGMENTS` (ready)
- #6704 `RECORD_MEETING_SESSION_LEDGER` (shared ledger and desktop admission seam)
- #6705 `CAPTURE_DESKTOP_AUDIO_SESSION` (desktop audio adapter `app/heimdal/desktop_audio_capture.py`: starts only through the #6702 start command, closes the input on pause/stop before the state changes, exposes state, input source and controls to the surface, and reports any device or sink failure as not recording)
- #6706 `ASSEMBLE_MEETING_CONTEXT_BUNDLE` (meeting profile over production retrieval implemented in `app/meeting_context/context_bundle.py`)
- #6707 `OBSERVE_MEETING_CONTEXT_QUALITY` (timing and fallback metrics implemented in `app/observability/meeting_quality.py`)
- #6708 `SURFACE_PRIVATE_SIDECAR_CARDS` (private read-only card view in `app/meeting_context/sidecar_cards.py`, read by the Companion shell and an open canvas Chat session)
- #6709 `ANSWER_DIRECT_MEETING_QUESTIONS` (sourced read-only answers in `app/meeting_context/direct_question.py`; asked from either sidecar host since #6763)
- #6710 `PROPOSE_POST_MEETING_NOTE` (transcript-linked proposal and governed APPLY in `app/meeting_context/note_proposal.py`; reviewed and accepted from either host by proposal id since #6764)
- #6711 `ASSESS_MEETING_ARTIFACT_RETENTION` (assess-and-mark only, in `app/retention/meeting_artifacts.py`)
- #6768 desktop session runner (`app/meeting_context/desktop_session.py`): admits captured audio as desktop segments shorter than 20 s, transcribes each with the local-only S4 adapter and records it through `meeting_projection.record_desktop_derivation`, refreshes the meeting bundle and publishes source-linked cards on new turns, then closes the session and finalizes the transcript inside a host-authorized governed write window. `tests/meeting/test_meeting_journey.py` runs the fixture-audio journey from capture through note acceptance.
- #6770 host controls (`app/meeting_context/capture_controller.py`): the shell's meeting capture card shows the owner-approved notice first. Start (`POST /api/companion/meeting-capture/start`, a sealed Companion route) needs the user's explicit start, the acknowledged notice hash and the typed title/agenda (D7). It is refused unless the selected vault is the configured meeting vault. One worker thread runs admission, local ASR and card refresh, so pause and stop close the microphone at once (KD-00A90743F170). Pause, resume and stop (`app/api/routes/meeting_capture.py`) write nothing to any vault and sit outside the pre-05C seal, so no selection or registry refusal can keep a microphone on. Stop closes the ledger session. `POST /api/companion/meeting-capture/finalize` (sealed) then writes the transcript only inside a GOV-token, context-bound window derived from the request's compatibility write context for the meeting's own binding. Otherwise it writes nothing and stays available. The shell runs finalize right after stop. Audio the hub could not store does not stop the recording (#7175): it is kept in memory (at most 128 MB) and stored in its own slot once a later segment is stored, or when the meeting stops. The capture status counts it as `waiting_segments`, counts audio that will never be stored as `lost_segments` (a gap in the transcript), and sets `transcription_failing` while local ASR fails; the card shows all three. Audio refused for missing consent is dropped together with any waiting audio, and waiting audio does not survive a runtime restart. A stopped meeting whose transcript is not saved does not block the next start (#7168): it is listed as `unsaved_meetings` in the capture status, and finalize saves it later by `meeting_id`, under the same authority. The list is lost when the runtime restarts; the meeting close path then saves the transcript. Chat shows the capture state read-only (`GET /api/canvas/sessions/{id}/meeting-capture`); control stays on the shell in v1. ffmpeg stderr is drained for the whole capture (KD-3AC6E8E1E061).
- #6774 one-time notice and optional metadata (`app/meeting_context/notice_acknowledgement.py`): owner decision 2026-12-09 (#6772, Wispr Flow-style capture) supersedes #6699 D3 and D7. A device acknowledges the notice once, as an append-only grant in the Heimdal consent ledger (scope `meeting_notice:<device_id>`) bound to the notice hash; a changed text needs a new acknowledgement. Every start still runs the S2 gate and writes its per-meeting consent receipt, using the device's recorded hash when the command carries none. Devices acknowledge through `POST /api/heimdal/meeting/device/acknowledge` and read the notice and their acknowledgement through `GET /api/heimdal/meeting/device/notice`; the shell's first start records the acknowledgement for its own device. Title and agenda are optional (an untitled meeting is named `Möte <date time>`) and editable with `POST /api/companion/meeting-capture/metadata` during and after the meeting; the edited title becomes the note proposal's default title.
- #6773 device-driven meetings (`app/meeting_context/device_audio.py`, routes under `/api/heimdal/meeting/device`, LAN/loopback/tailnet only): a capture device such as the owner's Mac (feature #6772) starts a live-assisted meeting with `POST /device/start` (`source` `manual` or `teams`; refused until the device has acknowledged the current notice), posts numbered 16 kHz mono 16-bit WAV segments of at most 20 s to `POST /device/{id}/audio?device_id=&seq=`, and pauses, resumes or stops it. Each segment is captured in its own request and acknowledged only once the capture took it; a repeated `seq` is acknowledged as a duplicate, skipped numbers are reported as gaps, and a skipped number posted later is refused (`segment_gap_closed`). Skipped numbers, and any after the last one taken up to the `last_seq` the device sends with stop, become missing segments in the finalized transcript, so a meeting with lost audio is never saved as complete. "Accepted" means handed to the live session, not yet durable, so the device keeps its audio until the meeting is finalized. Audio posted while paused or stopped is refused (409), so the device keeps it. The meeting runs through the same gate, runner, cards and controls as a shell meeting, needs the configured meeting vault to be the hub's selected vault, and `POST /device/{id}/stop` finalizes the transcript in a GOV-token, context-bound window; without that authority nothing is written and finalize stays available on the shell.
- #6772 Mac meeting capture (`HeimdalMacObserver`, in the native client repository; the slices are listed on #6772): the device client of the #6773 routes. The listener mixes the microphone and system audio into WAV segments, sends them in order from a durable outbox, closes capture at once on pause and stop even when the hub is unreachable, and keeps sent audio until the hub reports a finalized transcript. A floating pill and the hotkey ⌃⌥M control it. Teams auto-start (macOS 14.2 or later) watches the Teams app by default, reading only process audio state and window titles. Teams in a web browser is a separate setting, off by default, because another call in the same browser can be mistaken for Teams and recorded. The hub address comes from the environment variable `HEIMDAL_MEETING_HUB_URL` and must be a private IP address or a `.local`/`.internal` name; redirects are refused. Merged in source, not yet accepted: the owner's real Teams meeting against DEV remains.

Retention reclaim (deletion) is not filed. The external prerequisite `SHARED_RETENTION_POLICY_PROFILE`
(R0) is tracked by #6713 (children #6714-#6718; see `docs/SHARED_RETENTION_POLICY_PROFILE/README.md`)
and blocks the retention-assessment slice until its assessor (#6716) and candidate records (#6717) merge.

## Out of scope

- Mobile, room/in-person, and prerecorded-meeting capture.
- Email, CRM, and general web context.
- A bot that speaks in the meeting or exposes private assistance to participants.
- Automatic durable note writes or autonomous deletion based only on model output.
- A new interaction surface or a ninth system subsystem.
- A runtime integration registry, storage schema, or claim that the feature is shipped.

## Related documents

- `docs/HUMAN-FLOWS.md`, `docs/HUMAN_FLOW_TO_RUNTIME_MAP.md`, and `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md` §13
- `docs/MODULAR_ARCHITECTURE.md` and `docs/SYSTEM_BREAKDOWN_STRUCTURE.md`
- `docs/CAPABILITY_CONTRACT_MODEL.md` and `docs/INTEGRATION_FABRIC_CONTRACT.md`
- `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`
- `docs/INTERACTION_SURFACES_AND_AUTHORITY/README.md`
- `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`
