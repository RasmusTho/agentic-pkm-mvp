State: Target-state concept contract; the versioned policy profile and the read-only assessment capability are implemented, while candidacy, holds, reclaim and garbage collection are not enforced by the current runtime.
Doc role: Concept contract
Authority: Owns the value-aware assessment and physical retention/deletion policy across stored artifact classes. It does not replace class-specific lifecycle, persistence-surface, provenance, or authority contracts and does not prescribe a storage backend or schema.
Owner: Knowledge & Artifact owns retention semantics; Capability owns reusable AI-assisted assessment; Agent / Orchestration coordinates scheduled review; Integration Fabric supplies deterministic storage inventory and tier adapters; Governance / Authority owns deletion admission, garbage collection, and receipts.
Temporal class: timeless
Review cadence: event-driven
Source of truth: mixed
Last reviewed: 2026-12-03
Last verified against: docs/MODULAR_ARCHITECTURE.md, docs/SYSTEM_BREAKDOWN_STRUCTURE.md, docs/CAPABILITY_CONTRACT_MODEL.md, docs/INTEGRATION_FABRIC_CONTRACT.md, docs/MEETING_CONTEXT_ASSISTANCE/README.md, docs/CONTEXTUALIZATION_LAYER/ARTIFACT_LIFECYCLE_MODEL.md, docs/SEPARATING_PERSISTENCE_SURFACES/README.md, docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md, docs/CONCEPTS/TEMPORAL_VALIDITY_AND_STALENESS_CONTRACT.md, docs/PRIVACY.md, data/context/retention.yaml, data/context/security.yaml, app/media/transcribe.py, scripts/rotate_storage.py, config/retention/policy_profile.v1.yaml, app/retention/policy_profile.py, app/retention/assessor.py, app/retention/candidates_view.py

# Artifact Retention Policy Contract

## Purpose

This contract defines how Yggdrasil assesses artifact value, tracks storage use, and reclaims space
when a managed storage pool needs it. Available storage is a first-class input to the overall
retention decision: deterministic capacity checks determine when cleanup is needed and how much
space to reclaim, while AI-assisted assessment provides a reasoned relative priority for eligible
artifacts. The policy does not assign a fixed deletion date or delete material solely because it is
old, large, or a member of a particular artifact class.

The contract is target-state. It does not claim that the current runtime has a shared retention
service, value assessor, cold-storage implementation, or general artifact garbage collector.

## Scope and related contracts

The shared policy covers all stored artifact classes, including human knowledge artifacts, source
material, agentic memory, meeting audio and transcripts, context bundles, companion notes, receipts,
operational traces, indexes, caches, and other runtime projections. It does not collapse their
meaning or grant authority to edit or delete them.

This policy is distinct from:

| Concern | What it answers | Owner |
| --- | --- | --- |
| Semantic lifecycle | What developmental or lifecycle state an artifact is in | `docs/CONTEXTUALIZATION_LAYER/ARTIFACT_LIFECYCLE_MODEL.md` and class contracts |
| Persistence surface | Whether an artifact belongs to the writing, retention, or system surface | `docs/SEPARATING_PERSISTENCE_SURFACES/README.md` |
| Temporal validity | Whether claims may have become stale or drifted | `docs/CONCEPTS/TEMPORAL_VALIDITY_AND_STALENESS_CONTRACT.md` |
| Retrieval relevance | Whether an artifact is useful for a current query or context | Retrieval and salience contracts |
| Physical retention | Which storage tier an artifact occupies, its relative retention priority, and when it may be reclaimed under storage pressure | This contract |

High retention value does not mean that an artifact is current or authoritative. Cold storage does
not mean that an artifact is semantically `archived`. Deletion eligibility is not a lifecycle
transition such as memory rejection, machine-mirror discard, or note archiving.

## Retention assessment

The assessment evaluates the artifact and its context. It produces a relative retention score or
band, a confidence signal, an explanation, the evidence considered, the policy-profile version,
and the assessment time. It may recommend that a low-value artifact enter the deletion-candidate
pool. It does not set an expiry date or authorize movement or deletion. The chosen score
representation and profile values must be human-adjustable; they must not be hidden only in a model
prompt or hard-coded as an age/size cutoff.

Evidence considered includes:

| Signal | Retention implication |
| --- | --- |
| Uniqueness and ability to find or recreate the material | Hard-to-recover material has greater retention value; readily replaceable material may have less. |
| Human effort and development | Highly worked, refined, or synthesized material receives a strong value increase. |
| Access frequency and recent use | Often accessed material receives greater retention priority. Use signals are evidence of value, not proof of meaning. |
| Evergreen or user-defined long-term retention | Evergreen status or frequent use increases retention priority. An explicit user or legal hold excludes an artifact from automatic deletion until released. |
| File size and available storage | File size estimates reclaimable space, and remaining capacity guides whether and how much to reclaim. Size alone never lowers importance or makes an artifact eligible for deletion. Any configured influence of storage scarcity on the AI assessment must remain explicit and explainable. |
| Source quality and verification need | Poor source quality may increase the value of retaining the original for later verification. |
| Transcript quality and raw-audio value | A high-quality transcript can lower the unique value of raw audio; poor audio or transcription quality raises the value of retaining audio for review. |
| Legal, evidentiary, or other user-stated need | Explicit holds and user-defined requirements override a low model assessment until released by the human or an authorized rule. |
| Relations and dependencies | Consider whether another retained artifact relies on this artifact or would become unintelligible if it were removed. |

The AI assessor makes a reasoned trade-off across available evidence. It is not a deterministic
formula that mechanically sums these signals. Retention priority is relative and can change as an
artifact is used, linked, revised, better understood, or as a configured storage-scarcity signal
changes. Deterministic inventory independently measures available capacity, and storage pressure
sets the cleanup trigger and reclaim target. Pressure alone never mechanically downgrades importance
or widens low-score deletion eligibility. Time since creation may be evidence, but there is no
fixed age-based expiry or class-level deletion clock.

If evidence is missing, conflicting, low-confidence, or unavailable, the artifact does not enter
the deletion-candidate pool on that assessment. Keep its current placement and retry later. The
system does not substitute a blind age/size fallback for an uncertain value assessment. Routine
reassessment and cleanup run quietly; the human does not decide each artifact's fate one at a time.

## Assessment cadence and value bands

A target-state retention agent combines periodic, agentic reassessment with deterministic storage
measurement and cleanup controls. A review every few weeks is a reasonable initial cadence for
reassessing artifact value; the cadence remains configurable. Deterministic inventory and capacity
checks run more frequently. Low-capacity signals, substantive artifact changes, or other important
events may trigger an earlier targeted reassessment. The policy profile defines when a score is too
stale to support deletion; a pressure-triggered cleanup must refresh stale candidate assessments
before destructive action.

The policy interprets its configurable assessment into relative priority bands. These bands affect
tiering and deletion eligibility; they are not retention durations:

| Band | Required consequence |
| --- | --- |
| **High** | Keep in active storage and out of the deletion-candidate pool while the current assessment remains high. If active storage pressure cannot be relieved by eligible lower-priority material, report the capacity shortfall rather than moving or deleting high-priority material. |
| **Medium** | Keep out of the deletion-candidate pool while the current assessment remains medium. The policy may place it in a lower-cost tier when that relieves pressure on a particular storage pool. |
| **Low** | May enter the deletion-candidate pool when confidence and policy checks pass. It is not deleted merely because it was marked; it becomes eligible for reclamation only when storage pressure requires space and notice/authority checks pass. |

An artifact may remain in the candidate pool while storage is available; time in that pool is not a
deletion trigger. When space is needed, eligible candidates are considered in ascending retention
priority. If the available low-priority candidates cannot meet the reclaim target, surface the
shortfall instead of silently expanding deletion eligibility.

An explicit user or legal hold excludes an artifact from automatic deletion until released. A user
`Keep` action removes or postpones candidate status for a configurable number of review cycles, after
which the item is assessed again; an explicit `Hold` remains in effect until released. These
controls must be visible and easy to apply to a batch. Score interpretation, confidence
requirements, tiering, reassessment cadence and triggers, storage-pressure thresholds, candidate
notice behavior, and user controls belong in a documented, versioned, human-editable policy profile.
This contract owns the policy meaning; runtime binding and numeric calibration are follow-on
implementation decisions. The versioned profile is `config/retention/policy_profile.v1.yaml`
(loader `app/retention/policy_profile.py`); `data/context/retention.yaml` is not that profile, and
its relevance-ranking semantics are documented in the crosswalk below.

### Raw audio and transcript timing

For meeting audio, a usable completed transcript and its quality are evidence in the assessment of
the raw recording. Audio and transcript are assessed separately; retaining the transcript does not
automatically make the audio valuable to keep, and a poor or incomplete transcript can increase the
recording's value for verification. The assessment may mark audio as a low-priority candidate, but
the recording remains until storage pressure calls for reclaiming space and the notice and authority
checks pass. If transcription fails or is delayed, do not infer low value from the absence of a
transcript; reassess when better evidence is available.

## Retention assessment capability contract

This section is the typed capability contract for artifact retention assessment, written in the
thirteen-field shape of `docs/CAPABILITY_CONTRACT_MODEL.md :: Standard capability contract shape`.
It binds the assessment semantics above to a callable contract; it does not change them. The
runtime is `app/retention/assessor.py` (`assess_artifact`); see the implementation notes at the end
of this section.

- **Name** — `artifact_retention_assessment`.
- **Subsystem owner** — Capability (primary). Collaborators: Knowledge & Artifact owns the policy
  meaning, the evidence interpretation rules, the policy profile and candidate semantics; Agent /
  Orchestration schedules reviews and gathers the evidence bundle; Governance / Authority decides
  candidacy, holds and any effect; Observability / Fitness reports assessment outcomes. None of
  those responsibilities moves into the capability.
- **Purpose** — give a reasoned, explainable answer to "how valuable is it to keep this artifact,
  relative to other stored material, and how sure is that judgment?" so that policy can decide
  whether the artifact may be marked as a low-value candidate.
- **Inputs** — all explicit; the capability reads no hidden global state and does not fetch
  artifact content on its own.

  | Input | Type | Required | Constraints |
  | --- | --- | --- | --- |
  | `artifact_ref` | stable artifact identifier plus version or content digest | yes | Identifies exactly one artifact version; never a path glob or a batch. |
  | `artifact_class` | artifact class name from the class contracts | yes | Selects class-specific evidence interpretation; the capability does not reclassify. |
  | `evidence_bundle` | bounded list of evidence items, each with an `evidence_id`, a signal name from the evidence table above, and a value or bounded excerpt | yes (may be empty) | Bounded in size by the caller; carries metadata and short excerpts, not whole artifacts. Missing signals are absent, not defaulted. |
  | `profile_version` | policy profile version identifier | yes | The assessment uses only that version's band and confidence interpretation; an unknown version is refused. |

- **Outputs** — one typed assessment record per call.

  | Output | Type | Meaning |
  | --- | --- | --- |
  | `outcome` | `assessed` \| `unavailable` \| `insufficient_evidence` | Whether a usable judgment was produced. Only `assessed` carries a score. |
  | `score` | relative number in the profile's range, or null | Relative retention priority; not a retention duration or expiry. |
  | `band` | `high` \| `medium` \| `low`, or null | Band derived from `score` under `profile_version`. |
  | `confidence` | number in [0, 1], or null | Assessor confidence in the band. |
  | `rationale` | short human-readable text | Explains the trade-off made across the evidence; contains no verbatim artifact content beyond what the evidence bundle already carried. |
  | `evidence_ids` | list of `evidence_id` | The evidence items that the rationale relied on. |
  | `profile_version` | profile version identifier | Echo of the version applied. |
  | `assessed_at` | UTC timestamp | Assessment time; staleness is judged by policy against the profile's maximum age. |
  | `provenance` | record (see below) | Traceability metadata for this assessment. |

- **Allowed callers** — Agent / Orchestration runtimes running retention review, and governed
  internal callers that need an assessment of a specific artifact (for example, a class-specific
  retention flow such as meeting artifacts). Not called directly from an interaction surface to
  change state.
- **Authority class** — **read-only**. The capability returns an assessment record and nothing
  else. It does not set or clear candidate status, apply or release Keep or Hold, move or copy
  artifacts, change storage tiers, archive, or delete. Candidacy is a separate deterministic policy
  decision by Governance / Authority under the profile; a model-generated assessment never
  overrides a hold or authorizes an effect.
- **Side effects** — none beyond emitting the observability events below. Persisting the returned
  record is the caller's responsibility under the candidate/record contract, not the capability's.
- **Provenance requirements** — every record carries the capability name and version, the model
  and provider identity when inference was used (local only; see fallback), the `artifact_ref` and
  `profile_version` it was computed for, the `evidence_ids` used, `assessed_at`, and a correlation
  or trace identifier supplied by the caller.
- **Deterministic fallback** — when the local model is unavailable, fails, or returns output that
  does not validate, the capability returns `outcome: unavailable`; when evidence is missing,
  conflicting, or below the profile's minimum confidence, it returns `outcome:
  insufficient_evidence` or an `assessed` record whose confidence fails the profile threshold.
  Either way the artifact gets no candidacy from this assessment, keeps its current placement, and
  is retried at a later review. There is no blind age- or size-based substitute score, and no
  remote model call is made as a fallback.
- **Observability** — call counts, latency, outcome class (`assessed`, `unavailable`,
  `insufficient_evidence`), error class, band and confidence distributions, profile version, and
  whether the caller used the result. Logs and metrics carry identifiers, classes and outcome
  fields only; they never contain artifact content, excerpts, or the rationale text by default.
- **Maturity** — Active. The assessor implementation (R0-3, #6716) is tested against this contract
  in `tests/retention/test_assessor.py` and `tests/retention/test_assessor_uses_profile.py`.
- **Replacement strategy** — callers depend only on this record shape and the profile version, not
  on a model, prompt, or provider. A successor assessor (a different local model, a deterministic
  scorer, or a remoted implementation) attaches behind the same inputs and outputs; during a
  transition, `unavailable` remains the safe outcome. Records produced by an earlier assessor stay
  valid evidence until they are stale under the profile, and they keep their own provenance so that
  successor output is never mistaken for them.

Implementation notes (R0-3; bindings, not new meaning):

- The local model seam is the Ollama adapter (`app/model_access/ollama_http.py`), bound from the
  Ollama host variables and `RETENTION_ASSESSOR_MODEL`. It dials loopback, or a hostname the
  operator declares host-local in `RETENTION_ASSESSOR_HOST_LOCAL_HOSTS` (exact names; the DEV
  overlay declares its own Compose `ollama` service, #6807). A missing model, any other endpoint
  (including an undeclared container-network hostname) or the OpenAI-compatible base URL all yield
  `unavailable`; nothing is dialled outside the host.
- Evidence signals are the profile's evidence-factor keys plus the metadata signal `artifact_age`
  (time since creation). Evidence for a factor disabled in the profile is not passed to the model.
  An evidence bundle of only size/storage or age evidence, or a below-High judgment that cites only
  such evidence, returns `insufficient_evidence`.
- The band is derived from `score` by the profile cut-offs, never taken from the model. The record
  carries `recommends_candidacy` (Low band and confidence at or above `candidacy.min_confidence`)
  and a content-free `reason` class for non-assessed outcomes. `recommends_candidacy` is the
  contract's "may recommend"; candidacy itself, freshness, holds and Keep stay with the
  candidate/record layer.

## Physical retention and garbage-collection path

The physical retention state is separate from each artifact class's semantic lifecycle. A possible
path is hot storage → cold archive → deletion candidate → notice-cleared candidate → garbage
collection. These are placement and authority states, not age-based lifecycle deadlines:

1. **Inventory.** Maintain a machine-readable inventory of managed artifacts and copies, their
   storage pools/locations, latest retention score and confidence, assessment time/freshness,
   candidate and notice status, holds/dependencies, and estimated reclaimable bytes. Reconcile the
   inventory regularly against actual storage. Count deduplicated/shared physical data only once. Estimates
   should be shown by storage pool so operators can see how much space candidates could free there.
2. **Assessment.** On the configured cadence (initially, every few weeks is reasonable), the
   retention agent reviews value signals and proposes updated scores and candidate status. The
   deterministic inventory process measures usage and available capacity more frequently. Pressure
   or substantive changes may trigger a targeted reassessment; the model never directly changes
   files or storage state.
3. **Tiering.** When a specific pool is under pressure, the policy may move eligible lower-priority
   artifacts to a configured cold pool if that frees enough space in the pressured pool and
   preserves required access. High-priority material stays in active storage. Verify a copy before
   treating a move as complete. Track source and destination footprint separately; cold placement
   does not free total storage if the cold pool is also constrained.
4. **Deletion candidate and notice.** Low-priority, sufficiently assessed artifacts may be marked
   as candidates and listed in a low-noise batch notice or digest. Send a notice when an artifact
   first becomes a candidate or materially changes; do not repeat notices for unchanged candidates.
   The delivered notice is the final notice for that artifact version and starts its response
   deadline. Marking an artifact does not
   delete it. The notice is bound to the listed artifact version and assessment and includes
   identity, rationale, score/confidence, location/archive status, estimated reclaimable space,
   and the response deadline. A substantive content or scope change invalidates that notice and
   requires reassessment and a new notice before deletion. A batch `Keep` action removes or
   postpones candidate status under the configured policy; `Hold` excludes an artifact until
   released. A class contract may designate a rebuildable cache or index as eligible for class-level
   notice rather than a per-object notice. That class-level notice/profile satisfies the notice
   clearance check only for its enumerated artifact class; object identity, low-score eligibility,
   pool pressure, holds, and per-copy deletion receipts still apply. No action is required for
   routine background operation.
5. **Pressure-triggered reclamation.** A deterministic monitor detects when a storage pool reaches
   its configured pressure threshold and calculates a reclaim target. A deterministic selector
   chooses only notice-cleared, low-priority candidates that are eligible for that pool, beginning
   with the lowest current retention score and using their estimated physical reclaimable bytes to
   meet the target. No response to a successfully delivered final notice by its deadline counts as
   acceptance under the user's preconfigured policy. Failed delivery disqualifies that item from
   automatic deletion; use bounded retries and surface one consolidated exception. Immediately
   before deletion, Governance rechecks artifact identity/version, current assessment, policy,
   capacity need, location, and holds. A score change that makes an artifact ineligible, a
   substantive content/scope change, resolved pressure, or a hold cancels that deletion attempt.
6. **Insufficient candidates and receipt.** If eligible low-priority candidates cannot meet the
   reclaim target, do not silently lower the priority threshold or delete higher-priority material.
   Report the amount safely reclaimable and the remaining shortfall. Record a receipt for each
   completed copy-removal operation with artifact identity/version, assessment rationale and
   confidence, policy version, hold/notice checks, locations removed, estimated and actual bytes
   reclaimed, and GC result. A pool-level reclaim operation is complete when its requested copy set
   has been verified removed. Report an artifact as fully deleted only when no known managed copy
   remains; otherwise report remaining locations and the partial result. Receipts are stored
   artifacts and follow their own retention policy; related receipts may be consolidated so deletion
   records do not create an endless chain.

Reclamation may be copy-scoped. For example, a hot-pool pressure request may remove the hot copy
while retaining a verified cold archive; this frees space in the pressured pool without fully
deleting the logical artifact. A request for full artifact deletion must enumerate and address all
known managed copies. If a copy cannot be removed, report a partial result and do not report the
logical artifact as deleted. A failed or partial removal does not produce a successful receipt for
the affected copy set. Actual freed bytes are reconciled after the operation; predicted reclaimable
bytes are planning estimates, not proof of successful reclamation.

Policy configuration must make assessment factors, score bands, confidence requirements, review
cadence and triggers, per-pool pressure thresholds and reclaim targets, tiering, notice timing,
candidate eligibility, and user controls changeable without code changes. This contract does not
prescribe numeric defaults; the implementation must expose those defaults explicitly before
enabling deletion.

## Subsystem ownership

The retention policy composes existing subsystems; it does not create a retention subsystem or a
new deletion authority:

| Subsystem | Responsibility |
| --- | --- |
| Human Surface | Shows batched candidate notices and storage summaries; accepts `Keep`, `Hold`, and policy-control intent from the user. |
| Knowledge & Artifact | Owns retention-policy meaning, artifact identity/class semantics, evidence interpretation rules, and candidate meaning. |
| Runtime Projection | May maintain rebuildable indexes or views over artifact locations, scores, and reclaimable-space estimates; those projections do not decide value or authorize deletion. |
| Capability | Provides the reusable AI-assisted retention assessment as a typed, provenance-bearing function. It returns a score/rationale and never manages files or authorizes an effect. Its typed contract is `Retention assessment capability contract` above. |
| Agent / Orchestration | Schedules the periodic review (every few weeks is a reasonable initial target), gathers assessment inputs, coordinates deterministic checks, and prepares candidate batches. It does not own policy meaning or deletion authority. |
| Governance / Authority | Applies holds, notice, pressure, eligibility, and policy checks; admits tier moves and destructive cleanup; records receipts. |
| Integration Fabric | Supplies filesystem/storage adapters and deterministic measurements for available, used, and reclaimable bytes by storage pool. |
| Observability / Fitness | Reports assessment quality, storage pressure, estimated versus actual recovered space, cleanup failures, and policy outcomes without logging artifact contents by default. |

## Authority, provenance, and lifecycle boundaries

- The retention agent coordinates periodic review, deterministic capacity measurement, and
  candidate preparation. The assessor returns a relative score and rationale; it never moves,
  archives, or deletes an artifact.
- Knowledge & Artifact owns assessment meaning and candidate semantics. Integration Fabric
  supplies storage inventory and storage-tier adapters. Runtime Projection may maintain rebuildable
  inventory views but does not become the authority for artifact value or deletion.
- Governance / Authority admits a tier move or pressure-triggered deletion under the current policy
  profile and records the receipt. A model-generated assessment does not override a hold or
  authorize an effect.
- The policy does not relabel an artifact's semantic class, imply that cold placement is
  `archived`, or use `discarded` as a universal artifact lifecycle state.
- Physical deletion is an explicit destructive effect authorized by the user's configured policy
  and a storage-pressure request. A delivered batch notice is the last chance to apply Keep or Hold
  to listed candidates; no response by the stated deadline is acceptance as specified above.
- Deletion must preserve enough non-content provenance to explain what policy decision occurred,
  while that receipt remains subject to this same policy.
- Copy locations and deletion outcomes must be inspectable. Replication delay, disconnected
  devices, or unavailable archive targets cannot be represented as completed deletion of all
  managed copies.

## Current-repository crosswalk

These existing rules have narrower roles and are not a unified physical retention policy:

| Existing surface | Current role | Boundary for this contract |
| --- | --- | --- |
| `config/retention/policy_profile.v1.yaml`, `app/retention/policy_profile.py` | The versioned, human-editable shared retention policy profile (v1) and its validating loader: band cut-offs, candidacy minimum confidence, assessment maximum age, review cadence, Keep postponement cycles, the nine evidence factors with on/off, `reclaim.enabled: false` (the loader refuses `true`, D5), and schema-only empty `pools`. | Binds numbers only; meaning stays in this contract. It is not an age or size cutoff and authorizes no reclaim. |
| `app/retention/assessor.py` | The read-only `artifact_retention_assessment` capability: one typed assessment record per artifact version from a bounded evidence bundle, through the local model seam (loopback, or a hostname the operator declares host-local). | Information only: it sets no candidate status, Keep or Hold, and moves, archives or deletes nothing. Unavailable or uncertain assessments never fall back to age or size. |
| `app/retention/candidates.py` | The deterministic candidate layer over assessments: an append-only, durable system-surface ledger of assessment records (one per assessment, keyed by artifact version) and human `Hold`/release/`Keep` controls. Candidate status is derived on read (Low band, confidence at or above the profile minimum, current profile version, fresh, no hold, no active Keep postponement or a reassessment after it, not class-excluded, not ineligible while open) and is never stored. A malformed ledger line fails closed. | A candidate mark is information only: the layer has no delete, move, archive or reclaim operation and nothing consumes candidate status for an effect in v1 (D5). A hold wins over any model output. |
| `app/retention/candidates_view.py`, `GET /api/companion/retention-candidates`, `companion-ui/companion-app/companion_ui/workspace/retention_candidates_view.py` | The read-only candidate list on the Companion UI rail: each current candidate with class, band, confidence, rationale and evidence ids, read from the ledger at `RETENTION_LEDGER_PATH`, by default `retention/ledger.jsonl` beside the instance vault registry, with a count of artifacts not yet assessed. Without a configured ledger it reports `not_configured`; a corrupt ledger is shown as unreadable, never as an empty list. | Information only (option B): the view declares no Keep, Hold, write or delete action and issues only a GET. Held, Keep-postponed and stale versions are absent because candidate status already excludes them. |
| `app/retention/meeting_trigger.py`, `retention assess-meeting` | Runs the assessment in the background after a meeting is finalized: one record per artifact class that exists, with bounded evidence. Due assessments of earlier meetings are retried only when the local model answered; there is no timer. | Assess and mark only (D5). It never delays or fails finalization. Without a reachable host-local model every record is `unavailable`, so nothing becomes a candidate. |
| `data/context/retention.yaml` | Declares `keep_if` and `downrank_if` relevance signals, including provenance, answerability, age, and context links. Repository search found no runtime consumer. | Keep its ranking meaning distinct; do not treat it as deletion permission or as the shared retention profile. |
| `data/context/security.yaml` | Lists embedding retention durations for external seed, curated, and evergreen content, plus security settings. | These are embedding/security-specific declarations, not cross-artifact deletion authority. |
| `docs/PRIVACY.md` | Describes local execution/logging posture and specific temporary media/outbox retention behavior. | Existing per-surface behaviors require reconciliation when a shared policy is implemented; this contract does not claim they are currently enforced uniformly. |
| `app/media/transcribe.py` | Provides a local/file-or-URL transcription path and writes transcript output; it is not live stream capture. | Raw-audio cleanup is specific to that path and is not a general media lifecycle manager. |
| `scripts/rotate_storage.py` | Rotates selected DuckDB/provenance files with operational count/age controls. | Operational database rotation is not artifact-value assessment or general garbage collection. |
| Canvas/session retention docs | Describe session-log retention and pinning questions for a particular interaction surface. | Session logs participate in the shared policy but keep their own artifact identity and provenance. |
| `ARTIFACT_LIFECYCLE_MODEL.md` | Defines class-specific semantic lifecycle states and transitions. | The retention policy governs physical placement and removal without borrowing or redefining those states. |

The crosswalk is a current-state snapshot for contract design. Before runtime implementation, audit
the affected owner docs and code paths again and align their local settings with the shared policy
without implying behavior that has not shipped.

## Related documents

- `docs/CONTEXTUALIZATION_LAYER/ARTIFACT_LIFECYCLE_MODEL.md`
- `docs/SEPARATING_PERSISTENCE_SURFACES/README.md`
- `docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md`
- `docs/CONCEPTS/TEMPORAL_VALIDITY_AND_STALENESS_CONTRACT.md`
- `docs/CONCEPTS/RECEIPT_TRACE_ACCOUNTABILITY_CONTRACT.md`
- `docs/MEETING_CONTEXT_ASSISTANCE/README.md`
- `docs/PRIVACY.md`
