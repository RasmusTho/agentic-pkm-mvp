State: SoT v5.5 Reality-MVP baseline locked.
Doc role: Reference
Authority: Current retrieval and optional rerank behavior for the runtime; retrieval semantics may evolve, but this doc should reflect the actual active path.

## v5.5 Baseline Delta (Current Reality)
- Registry watcher is the runtime default; legacy snapshot watcher is dev-only.
- DB outbox (Postgres) is the canonical queue; JSONL audit log is non-canonical and used for lag inspection.
- Watcher auto-run defaults on (`WATCHER_AUTO_EXEC=1`); set `WATCHER_AUTO_EXEC=0` for emit-only mode. LangGraph/Reasoning rollout remains opt-in.
- See `docs/STATUS.md` and `docs/ARCHITECTURE.md` for the current baseline and forward line.

## v6 Reading Boundary

`docs/plans/V60_ARCHITECTURE_TARGET.md` treats retrieval as a future reusable capability inside a
baseline-aware target operating model. This document still describes the current path.

For v6 planning, read current retrieval migration in stages:
- current-state bug fixes first: make missing scope/domain behavior conservative and avoid path as
  silent semantic authority;
- enabling work next: the runtime now has a small typed retrieval capability wrapper around current
  hybrid search plus optional provenance, relation, and view-freshness diagnostics. These inputs are
  metadata plumbing only; they do not change ranking, filtering, or default authority.
- capability seams delivered: retrieval now exposes an explicit typed contract (RetrievalRequest/RetrievalResponse with provenance and temporal-validity metadata per #573); orientation and resurfacing are delivered as minimal read-only runtime seams consuming derived signals only (`app/orientation/runtime.py`, `app/resurfacing/runtime.py` per #576/#577); derived salience/staleness signals are available as opt-in metadata per #571. These are accepted capability boundaries per the FINDING_AND_REORIENTING contracts (#392); no durable salience field is stored. Relation-aware ranking, full interaction-surface integration, and resurfacing-triggered mutations remain future work.

# Retrieval (Current Reality)

The default retrieval path is an in-process memory store (`app/retrieval/hybrid.py`) that combines:
- BM25 scores (lexical)
- embedding cosine similarity (semantic)
- a small token-overlap bonus

The final list can be optionally re-ranked via the rerank hook adapter.

Interpretation note:
- retrieval operates over runtime documents/projections, not directly over the full ontology of
  human artifacts.
- a retrieval hit is therefore a derived retrieval projection pointing back to an artifact that may
  currently be playing a source role.
- attentional salience may influence ranking or resurfacing logic, but retrieval itself is not the
  whole semantics of attentional relevance.

## Source-lineage proposal and shipped boundary (#4906)

At validation baseline `69e23e89ce5962c556af16cdf454026c2e1380fd`, production
`app/retrieval/hybrid.py::scoped_hybrid_search` partitions by scope/binding before
`_rank_eligible`, applies per-document top-k, and confines optional reranking to that eligible set.
`app/retrieval/production_bundle.py::emit_bundle_from_response` preserves ranked candidates
separately from selected included items. These paths do not implement generic source-family
collapse, task-specific family representatives, or cross-source evidence-independence assessment.
Existing exact-anchor support in YouTube acquisition is source-specific and does not prove that
every production retrieval result carries the complete target segment contract.

The [family-aware target proposal](architecture/retrieval-contract.md#family-aware-retrieval-proposal-4906)
is **proposed, not accepted and not shipped**. Its proposal-stage publication/merge cannot establish
semantic owner acceptance, corpus quality, or performance. Acceptance must name the exact owner
sections and [SLER evaluation/budget version](testing/invariant-tests.md#sler-proposal-evaluation-4906)
before an implementation breakdown; later runtime proof and owner-doc writeback are separate.
Current ranking, data shapes, compatibility scope heuristics, and store topology described here
remain the runtime baseline for that comparison.

## Hybrid Search (Current)
Entry point: `app/retrieval/hybrid.py:hybrid_search(query, k=8, ...)`

Capability wrapper: `app/retrieval/capability.py:retrieve(RetrievalRequest)` exposes the same
current hybrid path through typed request/response objects. ASK now consumes this capability seam,
and other surfaces can call the same contract without depending on ASK internals. The wrapper carries
query, scope/domain inputs, trace id, hit metadata, response `metadata.provenance`, response
`metadata.temporal_validity` flags, and optional diagnostics for relation/provenance inputs, view
freshness, or an opt-in salience/staleness signal payload seam. It adapts the current results; it
does not introduce relation-aware ranking, orientation, resurfacing, or a new retrieval agent.

Exact-source lookup is also owned by this capability. A consumer composes a bounded
`EvidenceReader` and supplies it on the request; the reader owns episode membership and source-side
validation, then returns normalized exact records. Retrieval never decodes a source envelope,
imports a consumer's storage implementation, or substitutes ranked/indexed material when a reader-
owned reference is missing. This keeps source representation changes behind the reader while making
the lookup substitutable at composition.

Retrieval also owns the read-side index boundary. `RetrievalIndexReadiness` reports `ready`,
`empty`, `unavailable`, `partial`, `stale`, or `wrong_scope` together with counts restricted to
the active binding set. Those counts come from the `VectorIndex` owner port, and warm-up is exposed
as `warm_retrieval_cache()`; interaction and operations consumers do not inspect the local
`MemoryHybridStore` or call its `all()` method. An empty scoped index is therefore a successful
empty retrieval, while unavailable, partial, stale, and foreign-scope states remain explicit
degradations. If warm-up is unavailable, the ASK HTTP and voice consumers return
`index_unavailable` rather than converting the outage into an empty answer.

Legacy compatibility adapter (#5707): `app/search/service.py:hybrid_search(query_text,
query_vector, *, k)` and its `search_hybrid` alias (both exported from `app.search`) are adapters
over the canonical `app/retrieval/hybrid.py:hybrid_search`. They pass the supplied query vector and
`k` through unchanged and project each canonical hit onto the legacy result attributes
(`object_id` = canonical `doc_id`, `score`, `payload`). The canonical implementation is the sole
authority for ranking (fusion and rerank defaults), scope filtering, eligibility, stored-vector
use, and durable-index cache freshness (generation check and rebuild). The former independent
full-text-first lookup with vector fallback is removed; legacy result ordering intentionally
converges onto the canonical ranking contract. The direct `bm25_search` / `vector_search`
utility APIs in `app.search` are unchanged and are not hybrid retrieval.

### Scoring
Per document, we compute:
- `bm25_norm` = normalized BM25 score
- `emb_norm` = normalized embedding similarity score
- `overlap_bonus` = fraction of query tokens present in doc tokens

Current weights (weighted linear fusion):
- `combined = 0.5*bm25_norm + 0.4*emb_norm + 0.1*overlap_bonus`

This weighted linear fusion is the ratified current topology (see
`docs/adr/ADR-0024-retrieval-topology.md`). The weights are an intentional first-pass **trust
encoding** — exact lexical match (BM25) weighted above fuzzy semantic match (embeddings), with a
small overlap bonus — not an arbitrary tuning artifact.

**Tuning config surface (ADR-0059 D3, #3404):** the fusion weights above, and the rerank gate
described in *Optional Rerank*, are no longer literals/inline env reads — they come from a single
typed `RetrievalTuning` config (`app/settings/models.py::RetrievalTuning`), settings-backed like
`EmbeddingProfiles`. `app.retrieval.tuning.get_retrieval_tuning()` resolves it from the active
settings bundle, caches it by bundle generation, and refreshes it on settings reload (never a
per-query `os.getenv`). `app/retrieval/hybrid.py::_rank_eligible` reads
`linear_weights` from it instead of the literal; `app/retrieval/hook_adapter.py` and
`app/retrieval/hybrid_rerank_hook.py` read the `rerank`/`rerank_top_k` gate from it. With no
override set anywhere, every field reproduces today's behavior exactly (parity-tested:
`tests/retrieval/test_retrieval_tuning_config.py::test_default_config_ranking_parity`).

**Selectable strategies (ADR-0059 D3 step 5, #3407) — implemented, not default:** `fusion="rrf"`
and `rerank="conditional"` are real, resolvable, exercised code paths, not reserved placeholders.
Neither is the shipped default: `fusion` stays `"linear"` and `rerank` stays `"off"` unless an
operator explicitly overrides them. **Flipping either default is a separate owner call gated on
eval evidence, recorded against ADR-0059** — this doc will say so explicitly if/when that happens;
until then, treat both as selectable-not-default.

- **Weighted RRF** (`fusion="rrf"`, `app/retrieval/hybrid.py::_weighted_rrf_combined`): per-signal
  rank lists over the BM25, embedding, and overlap-bonus scores — computed over the same
  eligible-only partition the linear branch uses — combined as `Σ w_s / (rrf_k + rank_s)`, then
  min-max normalized so the exposed `score` stays in `[0, 1]` (identical contract to `linear`).
  `rrf_signal_weights` covers the `lexical` (BM25) and `dense` (embedding) terms only; the overlap
  term uses a fixed internal multiplier (`_RRF_OVERLAP_WEIGHT = 0.2` in `hybrid.py`) chosen to
  preserve the same 5:4:1 ratio the linear defaults encode (0.5:0.4:0.1) against the RRF defaults'
  2x scaling (1.0:0.8) — it is not user-configurable, since it is not part of the lexical>=dense
  trust-hierarchy knob those two fields guard.
- **Conditional rerank** (`rerank="conditional"`, `app/retrieval/hook_adapter.py::maybe_rerank`): a
  deterministic score-margin gate, never a keyword classifier. It recomputes normalized BM25 fresh
  over the current admitted candidate set's texts (independent of which fusion strategy produced
  them) and skips the rerank hook when the top-1 vs top-2 gap is `>= rerank_score_margin` — the
  exact-match case where reranking measurably hurts. Otherwise it reranks exactly like `"always"`,
  and containment (`_contain_rerank`) applies identically either way.

Fields and defaults:
- `fusion`: `linear` (default; the formula above) | `rrf` (implemented, selectable, not default —
  see above; ADR-0059 D3 step 5 / issue #3407)
- `linear_weights`: `{bm25: 0.5, embedding: 0.4, overlap: 0.1}` — today's trust encoding, now visible
  config; override via `RETRIEVAL_LINEAR_WEIGHTS="bm25,embedding,overlap"` (e.g. `"0.5,0.4,0.1"`)
- `rrf_k`: `60` (used only when `fusion="rrf"`; 30-40 favors top-1 precision per the ADR-0059 audit
  citations — on very small corpora `k=60` flattens per-rank differences more than a smaller `k`
  would, see `## Eval evidence` on issue #3407's PR)
- `rrf_signal_weights`: `{lexical: 1.0, dense: 0.8}` — per-signal multipliers on `1/(k+rank)` for
  the BM25/embedding terms, `lexical >= dense` by default so the trust hierarchy survives the
  strategy swap; used only when `fusion="rrf"`
- `retrieve_depth`: `500` — **dormant by construction today.** The in-memory cache is full-corpus
  (every document is already scored regardless of this value); the field exists now so the config
  shape does not churn later if/when an ANN backend or a non-full-corpus cache makes it meaningful.
  Documented as dormant, not silently ignored.
- `rerank`: `off` (default, today's behavior) | `always` (reranks every result through the existing
  optional rerank hook) | `conditional` (implemented, selectable, not default — see above;
  ADR-0059 D3 step 5 / issue #3407)
- `rerank_top_k`: `100`
- `rerank_score_margin`: `0.2` — conditional-gate threshold; used only when `rerank="conditional"`

Env overrides (resolved once at process start, not per query): `RETRIEVAL_FUSION`,
`RETRIEVAL_LINEAR_WEIGHTS`, `RETRIEVAL_RRF_K`, `RETRIEVAL_RRF_SIGNAL_WEIGHTS`,
`RETRIEVAL_RETRIEVE_DEPTH`, `RETRIEVAL_RERANK`, `RETRIEVAL_RERANK_TOP_K`,
`RETRIEVAL_RERANK_SCORE_MARGIN`. A junk override value fails loud (raises) rather than silently
reverting to the default. The existing `RERANK_ENABLE`/`RERANK_TOP_K`/`RERANK_PROVIDER` env vars
keep working as overrides into this surface (compat): `RERANK_ENABLE` truthy maps to `rerank="always"`
when the new `RETRIEVAL_RERANK` knob is unset; `RERANK_TOP_K` maps to `rerank_top_k` when
`RETRIEVAL_RERANK_TOP_K` is unset; `RERANK_PROVIDER` is unrelated to this config shape and continues
to select the reranker implementation directly (`app/retrieval/rerank/provider.py`).

**Live serving path — durable index via a cache-through (KERNEL-05, #2870; G1res-1, #2981):** the
served source of truth is the durable Postgres/pgvector index (`PgVectorIndex` /
`store_vector_index`). The in-process memory store (`MemoryHybridStore` in `app/retrieval/hybrid.py`)
is a **cache-through** of that durable index, not an independently written truth —
`rebuild_from_durable_index()` (`app/retrieval/hybrid.py:268-309`) is the only production path
allowed to populate it, and it is warmed once at API startup (`_warm_retrieval_cache()` in
`app/api/app.py:177-193`, called from `lifespan`) so every retrieval entrypoint
(`app/retrieval/hybrid.py:hybrid_search`/`scoped_hybrid_search`, consumed through the typed
`app/retrieval/capability.py` wrapper) shares the same warmed cache. Freshness is bounded, not
per-query-live: `scoped_hybrid_search` revalidates the cache against a cheap durable
store-generation token (`PgVectorIndex.generation()`, `app/stores/pg.py`) at most once per a
configurable minimum interval (`_revalidate_cache_generation()`, `app/retrieval/hybrid.py:235-261`;
default/floor 1s via `RETRIEVAL_GENERATION_MIN_CHECK_INTERVAL_S`), and forces a full rebuild on a
generation mismatch — so a committed upsert/purge becomes visible without a process restart, bounded
by that check interval rather than being instantly live. **The token is identity-aware
(ADR-0059 D2, #3403):** it is `identity_hash:count:max(updated_at)`, where `identity_hash` is a
short stable hash of `vector_index_meta.identity_json` (empty-string component when no identity row
exists) — every `VectorIndex` implementation (`PgVectorIndex`, `MemoryVectorIndex`) computes it via
the shared `app/stores/base.py::identity_generation_component` helper. This closes a gap the
row-count/`max(updated_at)` token alone left open: an ADR-0052 repin that rewrites the stored
embedding identity WITHOUT rewriting any `store_vector_index` row now still moves the token and
forces a rebuild, instead of silently continuing to serve stale-identity vectors across a repin.
`_revalidate_cache_generation()` itself is unchanged — it only ever compares the token as an opaque
string. This closes the durable-spine direction ADR-0024
recorded and the once-per-process staleness gap that remained after KERNEL-05; see ADR-0024's
2026-07-05 status annotation for what is now superseded. Remaining scope under the RAG/memory
decomposition epic (#2314) is retrieval-quality work (RRF/HyDE/low-trust-weights/eval, next
paragraph), not the serving-path migration, which is delivered. Default retrieval is
metadata-filtered hybrid with **rerank off by default** (`RERANK_ENABLE` unset/false; see *Optional
Rerank*).

**The durable index is the vector read authority; the serving path never embeds documents
(ADR-0059 D1, step 2):** `rebuild_from_durable_index()` now passes each row's stored `embedding`
through to the cache document it builds, and `MemoryHybridStore._ensure_indexes()`
(`app/retrieval/hybrid.py`) computes only BM25/tokenization for documents that already carry a
preloaded vector — it never calls the document-embedding client for them. This closes the R1 gap
ADR-0059 recorded: previously every generation-mismatch rebuild re-embedded the entire corpus on the
**read** path, which scaled cost/latency with vault size and could fire the sanctioned Gemini
write-path fallback (ADR-0023/ADR-0052) from a query. Mixed-identity rows (CTI-2 fallback writes)
load as-is — they are dimension-matched and L2-renormalized by construction, so the cache scores them
the same way `PgVectorIndex.search()` already does. A durable row whose stored vector is
unexpectedly empty/missing does not fail the rebuild: it is logged and picked up by the store's
per-document lazy-embed fallback, scoped to that row only. The lazy-embed path otherwise exists only
for test-seeded corpora built directly via `set_documents()`/`add_document()` without an
`embedding` — it is unreachable from `rebuild_from_durable_index()` given ingest always writes
vectors. Query embedding is unchanged: embedded live, per query, with the primary identity (CTI-3).
See `docs/adr/ADR-0059-unified-retrieval-path-pgvector-read-authority.md :: D1`.

**Selectable-not-default, not future work:** RRF (Reciprocal Rank Fusion) over the weighted linear
sum is implemented — `docs/adr/ADR-0059-unified-retrieval-path-pgvector-read-authority.md`
(Accepted, owner-ratified 2026-07-10) is the ADR-0024-anticipated "new ADR" that adopts it as a
selectable, config-gated strategy (`RetrievalTuning.fusion="rrf"`, see above; ADR-0059 D3 step 5 /
issue #3407). It ships dark by config, not by missing code: the default stays `"linear"` until an
eval-gated owner call flips it. HyDE / query expansion and provenance-aware / low-trust signal
weights remain undecided future work, deferred behind the future `SearchPort` boundary
(`docs/ROADMAP.md :: Abstraction Layer Hardening`); adopting either is still a new decision. None of
this changes the current default scoring above. One related decision is already taken but not yet enacted:
Episode-closure decay — a derived, post-fusion rank multiplier per
`docs/adr/ADR-0058-event-horizon-closure-decay.md` (Accepted 2026-07-10), landing via ERE-06
(#3181); until that slice merges it is not current scoring behavior.

### Scope filter
Optional operational-scope filtering:
- the active scope is bound per request (#2921) and threaded from the ASK request into
  `scoped_hybrid_search`; `ASK_DOMAIN_SCOPE` remains the process-level default when a request binds
  none, and `bridge_domains` remains the explicit inclusion mechanism — both are compatibility
  labels for a narrower scope filter, not the full context model
- matching may use document payload markers such as `domain` / `bridge_domains`
- path- or `source_ref`-derived hints are runtime heuristics for current scope handling, not the
  full semantics of human context or artifact meaning
- the broader semantic replacement lives upstream in:
  - `docs/CONCEPTS/CONTEXT_TERMINOLOGY_CONTRACT.md`
  - `docs/CONCEPTS/CONTEXT_REPRESENTATION_POSTURE.md`
  - `docs/CONCEPTS/COGNITIVE_ONTOLOGY.md`
  - `docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md`
  - `docs/CONCEPTS/SALIENCE_AND_ATTENTIONAL_RELEVANCE_CONTRACT.md`

## Optional Rerank (Current)
Rerank is opt-in, gated by the `RetrievalTuning.rerank` field (see *Scoring* above; `off` by
default). It is still controlled by env vars, same effective knobs as before (ADR-0059 D3, #3404 —
compat preserved):
- `RERANK_ENABLE=1` to enable reordering (maps to `rerank="always"`)
- `RERANK_TOP_K` to limit how many results the reranker returns explicitly (maps to `rerank_top_k`)
- `RERANK_PROVIDER` selects the implementation (`none`, `mock`, `ce_local`, `ce_http`) — unrelated to
  the `RetrievalTuning` shape, read directly by `app/retrieval/rerank/provider.py`
- `rerank="conditional"` (deterministic score-margin gate, implemented — ADR-0059 D3 step 5 /
  #3407, selectable, not default) — see *Scoring* above

Implementation lives under `app/retrieval/rerank/` and is applied via `app/retrieval/hook_adapter.py`
and `app/retrieval/hybrid_rerank_hook.py`, both of which resolve the gate through
`app.retrieval.tuning.get_retrieval_tuning()`.

The compiled retrieval bundle is the production authority for the rerank gate and
top-k. `RERANK_ENABLE`, `RERANK_TOP_K`, and `RERANK_PROVIDER` remain visible
one-release bootstrap overrides; the provider override selects only the reranker
implementation, never an LLM provider.

## Output Shape
`hybrid_search` returns a list of dicts like:
```json
[
  {
    "doc_id": "…",
    "snippet": "…",
    "score": 0.62,
    "source_ref": "…",
    "payload": {}
  }
]
```

Interpretation:
- `doc_id` identifies the retrieval document/projection used in scoring.
- `source_ref` points back to the runtime-known location of the artifact or retained material.
- `payload` is retrieval metadata, not the canonical meaning of the artifact.

## Delta / Known Limits

### Derived orientation-signal boundary (contract only)

The current hybrid retrieval path does not claim an active/waiting/supporting/background filter.
`docs/CONCEPTS/ORIENTATION_SIGNAL_PROJECTION_CONTRACT.md` defines the future read-only seam:
admissibility precedes any orientation projection; generic vault notes and path zones do not establish
orientation; and an unknown/degraded signal cannot be silently used as a background exclusion.
Ordinary ASK retrieval remains governed by its existing scope, ranking, and citation behavior until a
separate implementation issue delivers the projection.
- This retrieval store is in-memory; it is not a durable vector DB.
- Rerank defaults to disabled (`RERANK_ENABLE` unset/false).
- Relation/provenance inputs and view-freshness diagnostics are carried as optional metadata only.
  They do not affect result ordering or filtering in the current slice.
- Salience/staleness signal payload is capability-level metadata only and is included only when
  callers explicitly opt in (`include_signal_payload=True`). Retrieval does not derive these signals
  from persisted artifact payload or state-axis labels.
- Stale/partial/unknown view reporting is runtime honesty from existing status signals. It is not a
  multi-replica freshness guarantee and does not fail retrieval by itself.
- Query-independent resurfacing now has a separate read-only runtime seam
  (`app/resurfacing/runtime.py`) that derives relevance-change candidates from runtime status signals
  and emits operator-visible receipt/status summaries with explicit "why now" signal provenance.
  It does not write artifact state and does not run on the active retrieval query path.
