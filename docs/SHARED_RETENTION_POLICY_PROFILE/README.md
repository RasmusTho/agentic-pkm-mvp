State: Filed 2026-12-03 after owner approval. Parent #6713; R0-1=#6714, R0-2=#6715, R0-3=#6716, R0-4=#6717, R0-5 (candidate list)=#6718. Not shipped.
Doc role: Feature-breakdown draft for an external prerequisite
Authority: Proposes how to decompose R0 `SHARED_RETENTION_POLICY_PROFILE`. It does not change `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md`, which stays the canonical owner of the policy meaning.
Owner: Knowledge & Artifact (policy meaning and profile); Capability (assessor); Governance / Authority (holds, candidate admission)
Temporal class: tactical
Review cadence: event-driven
Source of truth: derived
Last reviewed: 2026-12-03
Last verified against: docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md, docs/MEETING_CONTEXT_ASSISTANCE/README.md, docs/MEETING_CONTEXT_ASSISTANCE/ASSESS_MEETING_ARTIFACT_RETENTION.md, docs/CAPABILITY_CONTRACT_MODEL.md, docs/GOVERNED_ARCHIVAL_FLOW/README.md, issues #4381 #5062 #6521 #6526 #6699 #6711

# Shared Retention Policy Profile (R0) — Breakdown Draft

## 1. Why this exists

`#6711` (`ASSESS_MEETING_ARTIFACT_RETENTION`, slice S11 of parent `#6699`) is `agent:blocked` on an
external prerequisite, R0 `SHARED_RETENTION_POLICY_PROFILE`, which has no issue. The shared retention
contract (`ARTIFACT_RETENTION_POLICY_CONTRACT.md`) states the meaning but explicitly leaves three
things unbuilt: the human-editable **policy profile**, the typed **value-assessor capability**
("follow-on capability specification"), and **per-pool thresholds**. Nothing in the repo implements
them (`tests/retention/` does not exist; `data/context/retention.yaml` is relevance ranking only).

Fixed frame (owner decision 2026-12-03, D5): v1 **assesses and marks candidates only; nothing is
deleted.** Local-first (D2: local-only).

## 2. Overlap search (issues and PRs, 2026-12-03)

| Item | State | Overlap with R0 | Verdict |
| --- | --- | --- | --- |
| #4381 builderops: temporal-intention retention and physical erasure | open, blocked on ADR-0065 / TIA-02 | Retention of BuilderOps canonical rows, receipts, backups. A different domain (Builder System) and about erasure mechanism. | No overlap. Do not reuse; do not block on it. |
| #4378 / #4380 / #4375 (BuilderOps temporal intention) | open, blocked | Same Builder System family as #4381. | No overlap. |
| #6521 (closed) / #6524 / #6526 / PR #6527 | specified; reclaim + verification open | Docker image retention on DEV/TEST hosts: deterministic reclaim of disposable images by capacity. No value assessment, no artifacts. | No overlap. Shares only the idea "capacity admission before effect"; do not couple. |
| #5062 governed archival flow (children #5063–#5069) | open, blocked | Owns *how* an artifact is moved/archived/restored/erased per class (owner-native adapters, receipts). R0 owns *whether* an artifact is a low-value candidate. | Adjacent, complementary. R0 emits assessments; GAF is a possible later executor of tiering/removal. R0 must not build archive mechanics. |
| #5336 AUTOOPS-07 | open, blocked | Adapts GAF. | None. |
| PR #5692 | merged | Wrote the contract and roadmap/capability-model rows (docs only). | Source of R0. |
| PR #6712 / #6699 / #6700–#6711 | merged / open | Consumer. #6711 consumes R0. | R0 is its prerequisite. |
| `app/media`, `scripts/rotate_storage.py`, `data/context/security.yaml` | code | Per-surface retention behavior listed in the contract crosswalk. | Left untouched; reconciliation is a deferred follow-on. |

No existing open or closed issue covers the profile, the assessor capability, or candidate marking.
Filing R0 does not duplicate anything. Re-run the live duplicate check immediately before filing.

## 3. Source classification

- **Source level:** cross-subsystem contract (already authoritative at
  `ARTIFACT_RETENTION_POLICY_CONTRACT.md`) plus one contained **capability** (artifact retention
  assessment, already named in `CAPABILITY_CONTRACT_MODEL.md` as "Planned; full typed contract
  follow-on"). R0 is not a user-facing feature.
- **SBS class:** Product/Runtime System. Primary owner Knowledge & Artifact (profile, candidate
  semantics); Capability (assessor); Governance / Authority (hold + candidate admission);
  collaborators Agent/Orchestration (later, scheduling) and Integration Fabric (later, pool
  inventory).
- **Hub issue:** one parent *contract* issue ("R0 shared retention policy profile, assess-only"),
  `agent:blocked` until children land; its acceptance stays on the contract's assess-only subset.
  The contract doc is not duplicated into a second directory; this directory holds only the
  breakdown and task text.

## 4. What R0 needs for #6711, and what it does not

#6711's four ACs need: a per-class assessment record, a "low confidence ⇒ not a candidate" rule, a
hold that excludes candidacy, and an "open session ⇒ not a candidate" rule. They do **not** need
storage-pool inventory, pressure thresholds, tiering, notices or garbage collection. So:

- In R0 scope: profile, assessor contract, assessor implementation, candidate eligibility + hold.
- Deferred (unfiled, blocked by D5): pool inventory, per-pool pressure thresholds and reclaim
  targets, cold tier, notice/digest, pressure-triggered reclaim, receipts. The contract says pool
  thresholds and numeric defaults must be exposed "before enabling deletion", so they are
  correctly last and are not needed to ship assess-only.

## 5. Proposed slices

Each is one bounded issue, `fresh_issue_agent`, helper budget 0. Hard edges name the missing
artifact. Everything else can run in parallel.

### R0-1 `DEFINE_RETENTION_POLICY_PROFILE` (Knowledge & Artifact)

- Add a versioned, human-editable profile file (proposed `config/retention/policy_profile.v1.yaml`)
  with a schema, loader and validator. Fields: profile version; band cut-offs (high/medium/low);
  minimum confidence for candidacy; maximum assessment age before it is stale; Keep postponement in
  review cycles; review cadence; evidence-factor list (the contract's nine signals) with
  per-factor on/off; `reclaim.enabled: false` and an empty `pools:` section (schema only).
- The profile must not be an age/size cutoff and must not hide values in a prompt. The loader
  refuses a profile that sets `reclaim.enabled: true` while D5 stands.
- Hard prerequisites: none.
- AC1 Profile loads, validates and reports its version.
  Verify: `tests/retention/test_policy_profile.py::test_profile_loads_and_exposes_version`
- AC2 Invalid profile (missing band, confidence out of range, unknown factor) is rejected with a
  named error, never defaulted silently.
  Verify: `tests/retention/test_policy_profile.py::test_invalid_profile_rejected`
- AC3 `reclaim.enabled: true` is refused in v1.
  Verify: `tests/retention/test_policy_profile.py::test_reclaim_enabled_refused`
- AC4 Profile is wired into the assessor's production call path, not only unit-tested. (Enforcement
  AC; asserted from R0-3's call site.)
  Verify: `tests/retention/test_assessor_uses_profile.py::test_assessor_reads_profile_at_call_site`
- SBS Impact: primary Knowledge & Artifact; write class: config only; persistence: none; new
  contract: policy profile schema; owner-doc impact: will-update-in-PR (contract "Current-repository
  crosswalk"); boundary risk: do not repurpose `data/context/retention.yaml`.

### R0-2 `SPECIFY_RETENTION_ASSESSMENT_CAPABILITY` (Capability, docs-only)

- Write the typed capability contract in the `CAPABILITY_CONTRACT_MODEL.md` field shape: inputs
  (artifact reference, class, bounded evidence bundle, profile version), outputs (relative score and
  band, confidence, rationale, evidence ids, profile version, assessed-at), authority class
  read-only, fallback ("unavailable/low confidence ⇒ no candidacy, keep placement, retry later"),
  provenance, observability (no artifact content in logs), maturity, replacement strategy.
- Hard prerequisites: none (references the profile by version only).
- AC1 Contract covers all thirteen required fields and states read-only authority.
  Verify: doc target `docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md :: Retention assessment capability contract`
  plus `tests/docs/test_capability_contract_shape.py` if such a guard exists, otherwise a reviewer
  checklist in the PR.
- AC2 `CAPABILITY_CONTRACT_MODEL.md` example row points at the new section and maturity moves from
  "Planned" only when R0-3 merges.
  Verify: doc diff target `docs/CAPABILITY_CONTRACT_MODEL.md :: Examples`.
- SBS Impact: primary Capability; docs-only; owner-doc impact: updates the two docs above.

### R0-3 `IMPLEMENT_RETENTION_ASSESSMENT_CAPABILITY` (Capability)

- Implement the read-only assessor against R0-2, reading the R0-1 profile. Returns a typed record.
  Runs through the existing local model seam only (D2); with no local model available it returns
  `unavailable`, never a guess. Pass bounded excerpts and metadata, not whole artifacts; log no
  content.
- Hard prerequisites: R0-1 (profile loader), R0-2 (typed contract). Both are missing artifacts.
- AC1 Returns score/band, confidence, rationale, evidence, profile version, timestamp.
  Verify: `tests/retention/test_assessor.py::test_returns_full_typed_record`
- AC2 Missing, conflicting or low-confidence evidence yields no candidacy signal.
  Verify: `tests/retention/test_assessor.py::test_insufficient_evidence_no_candidacy`
- AC3 Size alone and age alone never lower the band (contract rule).
  Verify: `tests/retention/test_assessor.py::test_size_or_age_alone_not_decisive`
- AC4 The assessor never mutates files or storage state; no import of a delete or move path.
  Verify: `tests/retention/test_assessor.py::test_assessor_is_read_only`
- AC5 No external provider is called when only local is configured (D2).
  Verify: `tests/retention/test_assessor.py::test_no_remote_call_in_local_mode`
- SBS Impact: primary Capability; write class: none (read-only); collaborators Knowledge &
  Artifact; boundary risk: LLM output must not become authority.

### R0-4 `RECORD_RETENTION_CANDIDATES_AND_HOLDS` (Governance / Authority + Knowledge & Artifact)

- Deterministic layer over assessments: stores each assessment as its own record; decides candidate
  status (low band AND confidence ≥ profile minimum AND assessment fresh AND no hold AND class
  contract does not exclude it); supports `Hold` (until released) and `Keep` (postpones candidacy
  for the profile's number of cycles); exposes an "ineligible while owner marks it open" predicate
  that #6711 supplies for session state. Nothing is deleted or moved. Storage location of records
  (system surface, rebuildable vs durable) is a design choice for the implementing issue, decided
  against `docs/SEPARATING_PERSISTENCE_SURFACES/README.md`.
- Hard prerequisites: R0-1 (thresholds), and R0-3 (record shape). Both missing artifacts.
- AC1 One independent record per assessed artifact (class, version).
  Verify: `tests/retention/test_candidates.py::test_record_per_artifact_version`
- AC2 A hold removes/excludes candidacy until released.
  Verify: `tests/retention/test_candidates.py::test_hold_excludes_candidacy`
- AC3 Keep postpones candidacy for the configured cycles, then reassessment applies.
  Verify: `tests/retention/test_candidates.py::test_keep_postpones_then_reassesses`
- AC4 A stale assessment cannot make a candidate (enforcement AC, asserted at the production call
  site that marks candidates).
  Verify: `tests/retention/test_candidates.py::test_stale_assessment_not_candidate_at_call_site`
- AC5 No code path from candidate status to deletion exists in v1.
  Verify: `tests/retention/test_candidates.py::test_no_reclaim_path_in_v1`
- SBS Impact: primary Governance / Authority; secondary Knowledge & Artifact; write class:
  system-surface records; new contract: candidate/hold record; boundary risk: candidate ≠
  authorization to delete.

### Candidate-visibility slice (only if the owner chooses it; see decision below)

`SURFACE_RETENTION_CANDIDATES` (#6718): Human Surface. Read-only list of candidates with rationale (and
optionally Keep/Hold actions). Hard prerequisite: R0-4.

### Deferred, not filed (blocked by D5; file when deletion is lifted)

`INVENTORY_STORAGE_POOLS`, `SET_POOL_PRESSURE_THRESHOLDS`, `NOTICE_AND_DIGEST_FOR_CANDIDATES`,
`RECLAIM_UNDER_PRESSURE_WITH_RECEIPTS`, `RECONCILE_EXISTING_RETENTION_SURFACES`.

## 6. Dependency graph and execution order

```
R0-1 ─┐
      ├─> R0-3 ─> R0-4 ─> (#6711 unblocked)
R0-2 ─┘            └──> [optional] SURFACE_RETENTION_CANDIDATES
```

R0-1 and R0-2 are independent and start in parallel. #6711 gains its blocker edge on R0-3 and R0-4
(replace "R0 has no issue" with those issue numbers). #6711 also keeps its own prerequisite on
MCA-S5 (#6704).

## 7. Cross-Task Invariants / Interaction Safety

- A candidate mark is information only. No R0 or #6711 slice may add a delete, move or archive
  call. Partial failure: if R0-4 records a candidate but a later archival adapter (GAF) is absent or
  blocked, nothing happens to the artifact.
- An assessment is bound to artifact version and profile version. A profile change makes old
  assessments stale for candidacy; they are reassessed, never reinterpreted.
- A hold wins over any model output, including when R0-3 and R0-4 run out of order or a hold is
  recorded after an assessment.
- Open-session artifacts are never candidates (#6711 supplies the predicate; R0-4 enforces it).
- Unavailable assessor (no local model, timeout) means "keep current placement, retry"; it never
  falls back to age/size.

## 8. Decisions the agent takes itself (revisable)

| Question | Decision | Why it is not the owner's |
| --- | --- | --- |
| Is R0 meeting-only or all classes? | Class-agnostic profile and assessor; first consumer is meeting classes; other classes opt in later. | Matches the contract's "all stored classes"; no new authority is granted. |
| Where does the profile live and in what format? | Proposed `config/retention/policy_profile.v1.yaml`, versioned, schema-validated. | Engineering default; revisable in R0-1. |
| Numeric defaults (bands, min confidence, staleness, Keep cycles, cadence of a few weeks) | R0-1 proposes explicit defaults, all editable without code changes. | Contract says defaults are exposed and editable; the owner can edit later. Deletion stays off, so a poor default cannot destroy anything. |
| Which model assesses? | Local only (D2). If none is available the result is `unavailable`. | Already decided by D2; no remote calls to disclose. |
| What does the assessor read? | Metadata plus bounded excerpts; no content in logs. | Privacy posture follows D2 and PRIVACY.md; revisable in R0-3. |
| Pool thresholds, notice timing, silence = acceptance | Deferred; contract already states silence-as-acceptance. | Not needed while D5 holds. |
| Overlap with #4381 / #6526 / #5062 | Kept separate (section 2). | Different domains; no decision needed. |

## 9. Owner decision (the only one that is genuinely the owner's)

**DECIDED 2026-12-03 by owner: option B (read-only candidate list, no Keep/Hold actions in the view).** Filed as #6718. The original question follows.

*Skrivet för ägaren, på vanlig svenska.*

**Fråga: Hur ska du se och styra de artefakter som markeras som kandidater i v1?**

Bakgrund: I v1 raderar inget något. Systemet bedömer bara hur värdefull t.ex. en ljudinspelning
är och märker de minst värdefulla. Utan någon vy blir märkningen osynlig, och först när radering
tillåts senare skulle du upptäcka vad som markerats.

| Alternativ | Vad du får | Konsekvens |
| --- | --- | --- |
| A. Ingen vy i v1 | Märkningen sparas, men du ser den inte. | Minst arbete, #6711 kan levereras snabbast. Du kan inte kontrollera bedömningarna förrän senare. |
| B. Skrivskyddad lista | En enkel lista över kandidater med motivering. | En liten extra uppgift. Du kan granska om bedömningarna verkar rimliga innan radering någonsin införs. |
| C. Lista plus Behåll/Lås | Som B, och du kan klicka "Behåll" eller "Lås" per artefakt. | Mer arbete. Skyddet finns på plats innan radering införs, men det är mer än v1 kräver. |

**Rekommendation: B.** Du får insyn och kan bedöma kvaliteten, men slipper bygga skyddsknappar som
inte behövs förrän radering finns. Hög säkerhet i att A är för lite eftersom kontraktet kräver att
kandidater ska vara synliga. Om du inte svarar: A, och en extra uppgift filas senare utan att
blockera #6711.

## 10. Filing plan (after owner approval, in the filing session only)

1. Live duplicate re-check (`docs-to-issue :: Before creating any Issue`).
2. Parent contract issue + R0-1..R0-4 (+ visibility slice if B/C) with `## SBS Impact` sections
   (the bug-to-issue template omits it; issue-shape fails without it), `Verify:` on every AC,
   `agent:ready` for R0-1 and R0-2, `agent:blocked` + `action:wait-dependency` for R0-3 and R0-4.
3. Write `github_issue:` back into each task spec in the same PR; register this directory and its
   task files in `docs/DOCS_INDEX.md`.
4. Update #6711 and `docs/MEETING_CONTEXT_ASSISTANCE/README.md :: Dependencies and sequencing` to
   point at the new issue numbers instead of "R0 has no issue".
5. Squash-merge; PR needs Final-Review-Rounds in the pr-contract.

## 11. TCD hint

R0-1: Sonnet-class / medium (config + validator). R0-2: Opus / medium (docs contract).
R0-3: Opus / high (LLM boundary, read-only guarantee). R0-4: Opus / high (authority/hold
semantics). Visibility slice: Sonnet / medium.
