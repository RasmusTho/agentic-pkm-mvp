---
name: Failure to Eval Capture Loop
description: Draft every schema_violation dead-letter and every UNKNOWN classification as an eval-case candidate with full provenance; a human records the draft decision, and a separate reviewed change integrates it into a golden set or fixture
task_id: KERNEL-15
source_anchor: "docs/audits/SYSTEM_REDESIGN_CORRECTNESS_KERNEL_2026-07-02.md :: §5.4"
parent_capability: RUNTIME_CORRECTNESS_KERNEL
prerequisites: [KERNEL-12, KERNEL-13]
depends_on: [DEAD_LETTER_HEALTH_SIGNAL.md, INTENT_CLASSIFICATION_GOLDEN_SET.md]
can_parallelize_with: []
---

# Failure to Eval Capture Loop

## Purpose

Eval ground truth in a probabilistic system is accumulated **adjudicated history**, not a-priori
labels (audit **§5.4**, RQ4). Today dead-letters and misclassifications vanish into logs
(`outbox.event.dead_lettered` → JSONL; `intent_classifier` `_defaulted` → nothing durable). This task
closes the loop by preserving each failure as a candidate for human adjudication and later,
separately reviewed integration into regression coverage.

## What This Task Does

- On every dead-letter with reason `schema_violation` (KERNEL-08/12 emit these), draft an eval-case
  candidate. On every `UNKNOWN` classification (KERNEL-07 surfaces these), draft a
  `classification_case.v1` candidate.
- The draft is a **companion-note-class artifact** in the vault system folder, following
  `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md`: system-owned location resolved via
  `get_vault_system_dir_rel()` (the layout-aware system folder, e.g. `⚙️ System/`), not the human
  writing surface, not the DB. This honors the storage-substrate rule — human-reviewable, long-lived
  material belongs in notes.
- Each draft carries **full provenance**: `trace_id`, source event (topic + original event id),
  and a payload snapshot. Enough for a reviewer to reconstruct the failure without log archaeology.
- Drafts land in a **file-based human review surface** that *mirrors the shape* of the existing
  pattern (`app/agent_memory/review_queue.py` + `materialize_promoted_memory` in
  `app/agent_memory/materialization.py`): a WriteGuard-gated, candidate-only file and an explicit
  human disposition step. Intake never grants authority. Promotion or rejection uses the shared
  GOV adapter to issue and validate a DecisionToken bound to the reviewer, decision, write class,
  and exact draft resource before the state-owner status write. The state-owner write receipt and
  distinct GOV AuthorityReceipt are persisted through the existing receipt/outbox path before the
  disposition is acknowledged. If receipt persistence or acknowledgement is uncertain after the
  status mutation, `reconcile_pending_disposition_receipt` reuses the original GOV DecisionToken
  persisted with the durable terminal draft, reconstructs the state-owner receipt, and emits the
  same stable receipt event without minting replacement authority or performing a second status
  mutation. The state-owner and GOV receipt fields, including their timestamps and receipt ID, are
  derived from the durable disposition identity so an initial writer and concurrent exact retry
  converge on identical event content before either acknowledges success. Golden-set or fixture
  integration is a separate reviewed code change.
  It does **not reuse `MemoryCandidateReviewQueue`** — see "Reviewer surfacing" below for why that
  queue is memory-candidate-specific and an eval-dataset case is a distinct artifact class.
- The worker owns dead-letter auditing and acknowledgement. The process composition supplies
  `draft_dead_letter_case` and the schema-reason predicate. A draft failure is logged and
  cannot replace the original dead-letter outcome.
- Drafting is **WriteGuard-gated** like all vault writes: call
  `app/write_guard.py::WriteGuard.assert_writes_allowed(action)` before the vault write, matching
  `materialize_promoted_memory`'s use of `DEFAULT_WRITE_GUARD`.
- **No auto-promotion.** Human confirmation changes a draft from pending to promoted and records
  the adjudication. It does not write to a golden dataset or fixture. A separate reviewed change
  integrates a `classification_case.v1` case or a topic-schema fixture; that integration is the
  ground-truth step.

## Concretely

```bash
pytest -q tests/eval/test_failure_capture_loop.py
```

The tests inject a `schema_violation` dead-letter and an `UNKNOWN` classification and assert a draft
candidate appears with provenance, gated by WriteGuard, and is NOT auto-promoted.

## Why This Matters

This is the only sustainable answer to RQ4: ground truth is curated history. It converts the two
worst silent failures (dead-lettered events, misrouted intents) into permanent regression coverage,
feeding KERNEL-13's golden set from real production failures instead of hand-authored cases alone.

## Reviewer surfacing (deliberate divergence, delivered)

The spec said to *reuse the existing queue surface* (`MemoryCandidateReviewQueue`). Delivered
implementation mirrors its shape but does **not** reuse that queue, by design: it is
memory-candidate-specific end to end. Every entry is an
`app.agent_memory.candidate.MemoryCandidate` with a required `MemoryType` cognitive class,
activation-policy / working-context-recall semantics, and a promotion path
(`materialize_promoted_memory`) that writes a `semantic_memory` note into the agent-memory ledger;
the companion API projection (`_memory_review_candidate_projection`) hard-requires
`proposed_memory_type`. An eval-dataset case has no cognitive memory type; its eventual integration
destination is a golden-dataset file, not the memory ledger. Forcing it into that queue would
fabricate a `MemoryType` and materialize it as a memory note (a category error). Eval drafts
therefore live in their own file-based surface (`<system_dir>/eval_drafts/` with `status`
frontmatter).

A discoverable *pending-eval-drafts view* (distinct from the memory ledger) is **delivered** (#2871):
`app.eval.failure_capture.list_pending_drafts` scans `<system_dir>/eval_drafts/*.md` for
`status: pending` entries with full provenance (kind, trace_id, source event), and
`GET /api/eval-drafts` / `POST /api/eval-drafts/{draft_id}/decision`
(`app/api/routes/eval_drafts.py`) surface that list and wire the existing `promote_draft` /
`reject_draft` entrypoints to it — never touching `MemoryCandidateReviewQueue` or
`materialize_promoted_memory`. Real-traffic population of the dead-letter draft path still waits on
KERNEL-08 (#2770), the `schema_violation` producer; the surfacing view itself is not dormant. The
review **UI** itself stays out of scope (W7/W8, see below).

Promotion and rejection persist `decided_by`, `decided_at`, and reviewer `notes`
in the existing draft frontmatter, using the same WriteGuard and observed-byte
version check as the status change. The decision path separately records the
human-bound DecisionToken, state-owner status receipt, and AuthorityReceipt
through the shared outbox sink; WriteGuard health and OEF findings remain
neither authorization nor accountability. The decision API returns the same
values that were written. This keeps decision provenance with the draft and
prevents a stale concurrent edit from being overwritten.

To track a promoted draft's intended integration, include exactly one
standalone line in its decision notes, using the form that matches the draft:

- `integration_ref: golden-case:<case-id>` for `classification_case.v1` drafts.
- `integration_ref: schema-fixture:<repo-relative-path>::<test-name>` for
  `schema_violation` drafts.

The read-only `python -m app.eval.draft_reconciliation --vault-root
<vault-path> --repository-root .` report lists promoted drafts only and
resolves references against the checked-out repository. A golden case is
verified only when its ID occurs exactly once in
`docs/eval/classification_golden.yaml`. A schema fixture is verified only
when the confined repository-relative file contains exactly one matching
top-level test function; the file is parsed as syntax and never imported or
executed. Missing, malformed, duplicate, ambiguous, wrong-kind, escaped, and
not-yet-present references remain unverified. The report never edits a golden
dataset or fixture; integration remains a separate reviewed code change. Its
note-write and concurrency contract follows
`docs/contracts/OBSIDIAN_KNOWLEDGE_PORT.md`.

## Acceptance Criteria

- [ ] A `schema_violation` dead-letter produces a draft eval-case companion-note artifact in the
      system folder with full provenance (trace_id, source event, payload snapshot).
      Verify: `tests/eval/test_failure_capture_loop.py::test_dead_letter_drafts_case_with_provenance`
- [ ] An `UNKNOWN` classification produces a draft `classification_case.v1` candidate with provenance.
      Verify: `tests/eval/test_failure_capture_loop.py::test_unknown_drafts_classification_case`
- [ ] Draft writes go through WriteGuard; a blocked write-state prevents the draft, asserted through
      the production write path.
      Verify: `tests/eval/test_failure_capture_loop.py::test_draft_is_write_guard_gated` — asserts `WriteGuard.assert_writes_allowed` is invoked from the draft-write entrypoint.
- [ ] Explicit promote and reject transitions use the production GOV chain: a DecisionToken is
      bound to the human reviewer, decision action, `eval_draft_disposition` write class, and
      exact draft resource before the state-owner status mutation; the distinct state-owner write
      receipt and AuthorityReceipt are durable before acknowledgement. Missing or mismatched
      tokens leave the draft unchanged. If receipt persistence fails after the status mutation,
      explicit reconciliation reuses the original persisted DecisionToken and emits the durable
      AuthorityReceipt without minting replacement authority or repeating the status mutation.
      Repeating the same POST with the same authenticated principal, action, and notes resumes that
      reconciliation; a different reviewer, action, or notes is refused.
      Concurrent initial and exact-retry writers derive identical state-owner receipts,
      AuthorityReceipts, and event content from the durable disposition identity before either
      acknowledges success; JSONL's event-ID uniqueness seam makes the duplicate emission
      idempotent.
      The production POST route derives the reviewer actor from the authenticated GOV principal
      boundary; a client-supplied `decided_by` may only assert that same principal.
      Reconciliation accepts an existing event only when its outcome is `applied` and its
      PolicyDecision, DecisionToken, AuthorityReceipt, state-owner receipt, draft, action, and
      resource bindings all match the terminal draft, after the shared GOV adapter validates the
      persisted original authorization. It rejects a nested state-owner receipt whose outcome or
      writer identity is wrong and discovers a durable DB-only receipt before reconstructing one.
      Reconciliation reads configured sinks independently: a validated matching receipt in a
      readable sink can be replayed when another sink is unavailable or malformed. If no matching
      receipt is found and any configured source is unavailable, it fails closed rather than
      emitting a replacement; conflicting matching event payloads across sinks also fail closed.
      An event-ID conflict during JSONL append is not treated as sink unavailability and withholds
      acknowledgement even when the configured DB sink is writable.
      Readable empty sources still permit valid first-time recovery.
      OEF findings, traces, and WriteGuard health do not supply authorization or accountability.
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_disposition_uses_production_governed_chain`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_receipt_pending_reconciles_without_second_status_mutation`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_acknowledges_when_jsonl_sink_survives_db_write_failure`
      Verify: `tests/api/test_eval_drafts.py::test_receipt_pending_retry_reconciles_same_disposition_without_second_mutation`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_reconciliation_rejects_tampered_persisted_receipt`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_reconciliation_discovers_db_only_receipt`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_reconciliation_fails_closed_when_db_receipt_source_unavailable`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_reconciliation_rejects_conflicting_receipts_across_sinks`
      Verify: `tests/invariants/test_governed_effect_spine.py::test_eval_capture_jsonl_event_id_conflict_withholds_ack_before_db_fallback`
      Verify: `tests/api/test_eval_drafts.py::test_receipt_pending_retry_rejects_tampered_governed_token`
      Verify: `tests/api/test_eval_drafts.py::test_legacy_terminal_eval_draft_retry_fails_closed_without_minting_authority`
      Verify: `tests/api/test_eval_drafts.py::test_durable_receipt_with_lost_acknowledgement_returns_existing_receipt`
      Verify: `tests/api/test_eval_drafts.py::test_exact_retry_returns_jsonl_receipt_when_configured_db_is_unavailable`
      Verify: `tests/api/test_eval_drafts.py::test_exact_retry_returns_db_receipt_when_jsonl_source_is_corrupt`
      Verify: `tests/api/test_eval_drafts.py::test_malformed_receipt_jsonl_fails_closed_on_exact_retry`
      Verify: `tests/api/test_eval_drafts.py::test_concurrent_same_decision_posts_reconcile_one_terminal_mutation`
      Verify: `tests/api/test_eval_drafts.py::test_concurrent_initial_and_retry_receipts_converge_before_acknowledgement`
      Verify: `tests/api/test_eval_drafts.py::test_decision_route_rejects_request_identity_not_bound_to_auth`
- [ ] Candidate intake remains non-authoritative: promoting a draft records the human decision but
      does not itself change the golden dataset or fixture. Integration is a separate reviewed code
      change.
      Verify: `tests/eval/test_eval_draft_reconciliation.py::test_promoted_unintegrated_draft_is_reported`
      Verify: `tests/eval/test_failure_capture_loop.py::test_no_auto_promotion`

## How to Verify (Pre-Merge)

1. `pytest -q tests/invariants/test_governed_effect_spine.py::test_eval_capture_disposition_uses_production_governed_chain tests/eval/test_failure_capture_loop.py`.
2. Full `pytest -q -m "not pg"` + `RUN_INTEGRATED_RUNTIME_UAT=1 pytest -q -m uat_integrated_runtime`
   (vault-write path).
3. `ruff check app tests`.

## Parent-closure handoff (final child)

This is the last child of the capability. On merge, drive the parent-issue closure:
- Verify every `Verify:` target in the README "Capability acceptance criteria" is green on `main`.
- Trigger the owner-doc promotion PR (`docs/EVENTS.md`, `docs/DB_SCHEMA.md`, `docs/EMBEDDINGS.md`,
  `docs/HEALTH.md`, `docs/ARCHITECTURE.md`) reflecting shipped reality, per the README checklist and
  `post-merge-owner-doc`.

## Out of Scope

- The review UI itself (memory ledger/review UI stays W7/W8; reuse the existing queue surface).
- Operator-correction capture (§5.4 also names it; this task covers dead-letters + UNKNOWNs only).
- Changing companion-note eligibility policy.

## Related Docs

- `docs/audits/SYSTEM_REDESIGN_CORRECTNESS_KERNEL_2026-07-02.md :: §5.4`
- `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md`, `app/write_guard.py`,
  `docs/contracts/OBSIDIAN_KNOWLEDGE_PORT.md`
- `app/agent_memory/review_queue.py`, `app/agent_memory/materialization.py` (queue + promote pattern)

## Related GitHub Issues

One bounded issue (the final child; carries parent closure). TCD hint: Sonnet / high effort
(cross-surface loop: worker dead-letter path + classifier UNKNOWN path + vault companion-note write +
review queue). Escalate if the two failure sources need materially different draft surfaces.
