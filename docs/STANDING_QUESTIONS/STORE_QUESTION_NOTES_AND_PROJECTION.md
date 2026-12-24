---
name: Store Question Notes and Projection
description: Note-serialized, human-terminal Question store (vault-canonical, WriteGuard-seam) + rebuildable PG projection for query; system-owned bounded fields for evidence/candidate-answer pointers, human-owned text/status
task_id: SQ-01
source_anchor: docs/research/yggdrasil-closed-loops-ideation.md :: 3. Standing questions
parent_capability: Standing Questions
prerequisites: []
depends_on: []
can_parallelize_with: []
---

# Store Question Notes and Projection

## Purpose

Nothing durable exists today for "a question the owner wants answered eventually" — it lives in the
owner's head or scattered notes. This task builds the persistence substrate every other Standing
Questions task writes to or reads from: a vault-canonical Question note per standing question, and a
rebuildable Postgres projection for query, mirroring the Episode Resolution Engine's proven
note-store+projection pattern (`docs/EPISODE_RESOLUTION_ENGINE/EPISODE_NOTE_STORE_AND_PROJECTION.md`).

## What This Task Does

1. **Schema**: `schemas/question-note.schema.json` — `question_id` (`sq-<uuid>`), `scope`, `text` (the
   question itself, verbatim, human-owned), `status ∈ {open, answered, closed}` (human-terminal —
   see below), `created_at`, `registered_via ∈ {capture_intent, explicit}`, `standing_answer_ref`
   (pointer to the currently accepted answer note, null until first acceptance), `candidate_answer_ref`
   (pointer to a pending staged candidate-answer draft, null when none pending — system-owned bounded),
   `evidence` (system-owned, bounded, **append-only** list: `{artifact_ref, source_stream, matched_at,
   confidence_class, provenance_ref, quoted_span, `content_hash` (SHA-256 of the exact judged source
   bytes)}`), `last_matched_at` / `last_refreshed_at` (system-owned bounded timestamps). A hashless
   legacy evidence entry blocks normal QuestionStore reads and writes until
   [explicit recovery](#recover-legacy-evidence-without-content_hash) binds it to the exact
   historical bytes. Prose-mirror-of-schema section in this capability's README,
   consistent with `docs/architecture/*` contract style. `date-time` is the only `format` keyword in
   the schema. The production validation seam checks every non-null `format: date-time` value against
   a repo-local RFC 3339 grammar — four-digit proleptic Gregorian dates and numeric offsets through
   ±23:59 — before guarded note writes and when notes are parsed for projection rebuild; enforcement
   does not depend on optional host checker registration. **Leap-second policy (shipped):** a `:60`
   second is accepted only when the offset-adjusted UTC instant is `23:59:60` on a date listed in the
   hand-maintained announced leap-second table `app/standing_questions/question_store.py ::
   ANNOUNCED_LEAP_SECOND_UTC_DATES` (the 27 IERS-announced leap seconds, 1972-06-30 through
   2016-12-31; reviewed 2026-07-28). A legal *position* is not sufficient: every other `:60` value —
   including a syntactically well-formed June 30 / December 31 `23:59:60` where no leap second was
   announced — is rejected, never coerced. The table is deliberately offline (no network lookup at
   validation time) and requires manual maintenance when IERS announces a new leap second; until it is
   updated, a newly announced leap second would be rejected. The seam therefore enforces this
   documented, dated subset — not general RFC 3339 leap-second conformance.
2. **Ownership split, enforced not just documented** (`docs/FRONTMATTER.md :: Ownership: human vs
   system`): `text` and `status` are human-owned — the store's write path refuses any engine-authored
   mutation of these two fields at the seam, full stop, regardless of caller. `evidence`,
   `candidate_answer_ref`, `standing_answer_ref`, `last_matched_at`, `last_refreshed_at` are
   system-owned and bounded: the engine may append/update them, but every write is
   receipted and none is a second authoring surface for meaning.
3. **Store (guarded seam, same two-class write discipline as the Episode note store)**: writes route
   through `guard.assert_writes_allowed(action)` at the seam (action `standing_questions.write_note`),
   returning a `WriteReceipt`, following the `app/knowledge/write_ops.py` pattern
   (invariant `write_guard_asserted_at_every_write_seam`). Unlike the Episode note store's
   proposal-class default, a **newly created** Question note is written only via an already-confirmed
   registration (explicit human action, or an accepted capture-intent proposal per SQ-02) — there is
   no "proposed" Question-note state; the note either exists as an `open` question or it does not yet
   exist. Every existing-note system-field rewrite carries the exact-byte version observed with the
   note to the shared write seam. A concurrent human edit therefore conflicts before replacement and
   leaves the latest note bytes intact; system writers still cannot mutate `text` or `status`.
4. **Projection**: a rebuildable PG `standing_questions` projection (Alembic migration, forward-only,
   following the `decisions`/`episodes` projection precedent at `app/jobs/decisions_projection.py`) —
   vault notes are the SoR; the projection exists for query (open-question list, evidence-trail
   lookups, pending-candidate lookups) and must fully rebuild from vault (DRI discipline). At this
   boundary only, the projector converts the three values bound to Postgres `TIMESTAMPTZ` columns
   (`created_at`, `last_matched_at`, `last_refreshed_at`) to UTC literals Postgres will store,
   including its `BC` notation for RFC 3339 year `0000`. **The conversion preserves the instant
   except at two documented boundaries (shipped):** (a) an announced leap second is folded onto the
   following minute — Postgres has no `:60` representation, so a vault-canonical
   `2016-12-31T23:59:60Z` is stored as `2017-01-01 00:00:00+00`, one second later, on all 27
   announced dates; and (b) fractional seconds past the microsecond `TIMESTAMPTZ` resolves to are
   truncated, never rounded, since RFC 3339's `time-secfrac` is unbounded. Both folds happen in the
   projector, not in Postgres: a zero-fraction `:60` literal would be accepted and folded by the
   server, while a fractional `:60` literal errors; ordinary fractions beyond microsecond precision
   can be accepted and rounded, while literals exceeding the server's input-length limit error. The
   projector folds leap seconds and truncates fractions, never rounds them, so a server-side rounding
   carry cannot alter a second or cross a day boundary after a folded leap second. This makes the
   projection's chosen approximation explicit and keeps every value the write seam accepts
   rebuildable. Both are query-surface
   approximations, not a loss of canonical truth — the vault's canonical RFC 3339 strings remain
   unchanged and the projection fully rebuilds from them; `evidence[].matched_at` remains unchanged
   inside JSON rather than being adapted as a database timestamp.
   **Projection freshness boundary:** API GETs read the projection without rebuilding it, then compare
   its Question identities and query fields with the canonical notes. A mismatch or unavailable source
   returns an explicit degraded response instead of serving stale rows. Registration, review writes,
   and non-dry-run watcher ingestion rebuild the binding-scoped projection after the canonical note
   write; this rebuild remains the only projection writer.
5. **Id minting**: `question_id = sq-<uuid>`, distinct namespace from `ep-*` (episodes) and any other
   entity id space in the vault — the store rejects a caller-supplied id that does not match the
   `sq-` prefix.

## Recover legacy evidence without content_hash

Before upgrading a vault with older Question notes, run the read-only preflight
`iter_question_notes(vault_root, require_complete=True)` from `app.standing_questions.projection`.
When missing evidence hashes are the only schema errors, `LegacyQuestionEvidenceError.missing`
maps each affected vault-relative path to its zero-based evidence indices. A rebuild performs the
same check **before replacing any rows**. The list API returns HTTP 503 with
`question_evidence_recovery_required`, even if an earlier rebuild already lost the rows.
Matching and refresh log the affected paths and continue with healthy notes. Other malformed
notes still appear in the rebuild's `skipped_invalid` report.

1. Review the reported Question, its original evidence and its exact version. Confirm the selected
   vault, binding and canonical path `questions/<question_id>.md`. Retain a backup. Recovery is an
   explicit operator action, never a side effect of discovery, a GET or a rebuild.
2. For each missing index, obtain the original bytes and independently recorded SHA-256 from
   trusted, immutable history for that match. Verify the archive's origin and its association with
   the scope, artifact, stream, provenance reference and match time. The caller establishes archive
   authenticity. A mutable path, a matching quotation or a digest computed from today's file cannot
   establish historical identity. If the history is unavailable or ambiguous, leave the note and
   projection intact and keep the refusal visible until verified history is available.
3. Use the Python store seam below for one confirmed note. Supply every missing index together.
   The example assumes only index 1 needs recovery and `record` comes from the verified archive.

```python
from app.knowledge.write_ops import read_note_text_with_version
from app.standing_questions.question_store import HistoricalEvidence, QuestionStore, question_note_path

store = QuestionStore(vault_root)
original, version = read_note_text_with_version(store.vault_root / question_note_path(question_id))
# Review original and confirm this version before applying the recovery.
observation = HistoricalEvidence(
    scope=record.scope, artifact_ref=record.artifact_ref, source_stream=record.source_stream,
    provenance_ref=record.provenance_ref, matched_at=record.matched_at,
    content_hash=record.content_hash, raw_bytes=record.raw_bytes,
)
receipt = store.recover_legacy_evidence(
    question_id, expected_version=version, observations={1: observation},
)
```

The store checks identity, digest and verbatim quotation before a guarded, version-conditional
write. Quote comparison accepts the older matcher's universal-newline view. SHA-256 always
covers the unmodified bytes. Recovery fills only absent hashes and preserves the Markdown body, evidence order, provenance
and existing values. YAML formatting may change. Retain the `WriteReceipt` (writer
`standing_questions.legacy_evidence_recovery`) with the archive references and reviewed version.
On a conflict or interrupted write, re-read the note and recheck admission before retrying.
Never overwrite a newer version or replace a stored hash. After all affected notes pass preflight,
run `rebuild_standing_questions_projection(vault_root, vault_binding_id=binding_id)` from the
projection module. Check the inserted count, skipped paths and recovered questions in the list.
A failed rebuild can be retried from the recovered notes without repeating the vault writes.

## Concretely

The vault-canonical QuestionStore/schema and projection slice is delivered by #3329, but no
`questions` CLI group exists in `app/cli/` today — `python -m app.cli questions ...` does not
currently run. The block below is the remaining TARGET CLI shape, mirroring the already-shipped
`episodes` CLI (`app/cli/episodes.py`), not a description of current behavior.

```
$ python -m app.cli questions create --text "Should we migrate the retrieval index to BGE-M3 fully?" --scope work
→ WriteReceipt(operation="standing_questions.write_note", locator=vault://questions/sq-...)
$ python -m app.cli questions rebuild-projection   # projection rebuilds from vault, row-for-row
$ python -m app.cli questions show sq-... --json
{"question_id": "sq-...", "status": "open", "text": "...", "evidence": [], "standing_answer_ref": null}
```

## Why This Matters

Every downstream Standing Questions behavior — matching, refresh, review — reads or writes this
substrate. If the human/system field-ownership split blurs here, evidence-matching or answer-drafting
can silently rewrite the owner's own question text or flip its lifecycle state without an explicit
accept — exactly the failure mode the whole capability exists to avoid (candidate, not authority,
until the human decides).

## Acceptance Criteria

- [ ] AC1: Question notes validate against `schemas/question-note.schema.json`; a note with an
      unknown `status` value or a `question_id` outside the `sq-` namespace fails. Verify:
      `tests/standing_questions/test_question_note_schema.py::test_question_note_schema_validates_shape`
- [ ] AC2 (enforcement): the write path asserts WriteGuard **at the production seam** before any
      filesystem mutation and returns a `WriteReceipt`. Verify:
      `tests/standing_questions/test_question_store.py::test_write_asserts_guard_at_seam`
      (blocked-health snapshot → `WritesBlockedError`, no file written)
- [ ] AC3 (enforcement): an engine-authored write attempting to mutate `text` or `status` on an
      existing note is rejected at the production seam — the note is left byte-for-byte unchanged, and
      the rejection is logged/receipted. Verify:
      `tests/standing_questions/test_question_store.py::test_engine_cannot_overwrite_human_owned_fields`
- [ ] AC4: system-owned bounded fields (`evidence`, `candidate_answer_ref`, `standing_answer_ref`,
      timestamps) can be appended/updated by the engine, each write receipted, without touching
      `text`/`status`/`created_at`. Verify:
      `tests/standing_questions/test_question_store.py::test_engine_may_append_system_owned_fields_only`
- [ ] AC5: projection rebuild from a fixture vault reproduces the projection exactly (drop → rebuild →
      identical rows); projection is never written except by the projector. Verify:
      `tests/standing_questions/test_question_projection.py::test_projection_rebuilds_from_vault`
      (pg-marked)
- [ ] AC6: Alembic migration applies and is recorded forward-only, consistent with house migration
      style. Verify:
      `tests/standing_questions/test_question_projection.py::test_standing_questions_projection_migration_applies`
      (pg-marked)

## How to Verify (Pre-Merge)

```
ruff check app tests && mypy app
pytest -q tests/standing_questions/test_question_note_schema.py tests/standing_questions/test_question_store.py
pytest -q -m pg tests/standing_questions/test_question_projection.py   # on a pg-capable channel (mac mini)
pytest -q -m "not pg"
```

Laptop has no pg by design — pg-marked ACs execute on the mac mini test channel per house practice;
the PR states which gate ran where.

## Out of Scope

Registration paths (how a note first comes to exist — SQ-02); evidence matching logic (SQ-03);
candidate-answer drafting/refresh (SQ-04); companion UI review surface (SQ-05); question
deduplication/near-duplicate detection (a future refinement, not required for the first store).

## Restart / Durability Posture

Question notes are vault-durable (SoR), including their system-owned bounded fields. The PG projection
is rebuildable; losing it loses only query speed, never a question, an evidence link, or an answer
pointer. No in-memory state survives restart, and nothing user-facing depends on in-memory state.

## Related Docs

- `docs/EPISODE_RESOLUTION_ENGINE/EPISODE_NOTE_STORE_AND_PROJECTION.md` (the pattern this task copies
  structurally)
- `docs/FRONTMATTER.md :: Ownership: human vs system` (the field-ownership contract enforced here)
- `app/knowledge/write_ops.py` (guard-at-seam precedent), `app/knowledge/contracts.py::WriteReceipt`
- `docs/testing/invariant-tests.md` §Vault multi-writer (ADR-0055) — question notes obey the same
  optimistic-write rules

## Related GitHub Issues

One issue: `[Standing Questions] store-question-notes-and-projection: vault-canonical Question notes +
rebuildable projection`. Ready immediately (no prerequisites). **Tier 3 flag: ships an Alembic
migration** — the PR must declare it.
