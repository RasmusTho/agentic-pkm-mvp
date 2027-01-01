State: SoT v5.5 baseline + v6 active planning direction. Long-term Vault Browser capability contract; not a current-state claim that every concept named below is implemented today. The shipped read-only browser is bounded as `Vault Browser MLP v0` (see §6).
Doc role: Core SoT
Authority: Canonical contract for the Vault Browser as a human-first, vault-driven, governed navigation and orientation surface over the vault. Owns the capability definition, the nine core concepts, the action-class boundary, the MLP-versus-future capability map, and the non-goals/anti-patterns. Does not replace `docs/ARCHITECTURE.md` for current runtime baseline, `companion-ui/docs/PANEL_COMPANION_UI_CONTRACT.md` for Panel surface authority, `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md` for companion-note semantics, or `docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md` for topology rules.
Owner: Architecture / Companion UI product
Temporal class: strategic
Review cadence: event-driven
Source of truth: mixed
Last reviewed: 2026-06-02
Last verified against: docs/ARCHITECTURE.md, docs/COMPONENTS.md, docs/HUMAN-FLOWS.md, docs/FRONTMATTER.md, docs/EVENTS.md, docs/AGENTS.md, docs/AGENT_MEMORY/README.md, docs/CONTEXTUALIZATION_LAYER/README.md, docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md, docs/CONCEPTS/ARTIFACT_MODEL_AND_LIFECYCLES.md, docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md, docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md, docs/CONCEPTS/RECEIPT_TRACE_ACCOUNTABILITY_CONTRACT.md, docs/CONCEPTS/STATE_AXES_CONTRACT.md, docs/CAPABILITY_CONTRACT_MODEL.md, docs/INTERACTION_SURFACES_AND_AUTHORITY/README.md, companion-ui/docs/PANEL_COMPANION_UI_CONTRACT.md, governing issues #1251, #1252, and #1488.

# Vault Browser Capability Contract

> Audience: readers shaping how a human moves through, orients in, and returns to durable material in the vault. Read `docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md` and `docs/HUMAN-FLOWS.md` first for the vault and human-flow vocabulary; this contract describes the **browser capability** that projects over those surfaces, not new artifact classes.

This contract names the long-term Vault Browser capability and the rules every implementation of it must satisfy. It does not introduce new event types, new database schemas, or new runtime authority. It does not move folders or rename artifacts. It defines the shape that current and future Vault Browser work must remain consistent with so the browser does not silently become a DB-first explorer, a hidden automation surface, or a graph-primary UI.

## 1. Purpose

The Vault Browser is the human-first **navigation and orientation surface** over the vault.

It is a projection over:

- vault files (Markdown notes, attachments)
- artifact metadata (frontmatter, identity, lifecycle, review posture, trust)
- relations between artifacts (links, citations, derivations, companions, projects)
- activity (creation, edits, reviews, indexing, agent activity, resurfacing)
- artifact health (frontmatter validity, broken links, staleness)
- provenance (origin, source reference, identity source)
- governed actions (read, ui-only, bounded system writes, governance writes, agent proposals, blocked)
- agent proposals (metadata fixes, summary updates, resurfacing candidates, relation suggestions)
- receipts (records of governed/system action over artifacts)

It is **not only** a file picker, **not** a graph view, **not** a search box, and **not** an execution surface. It is the human's continuous instrument for answering, on the vault: *where am I, what is this, why does it matter, where did it come from, what state is it in, can I trust it, what has the system done around it, and what is safe to do next.*

The Vault Browser is part of a **cognitive prosthetic** system. Its job is to reduce orientation cost and preserve human agency over a vault used over many years.

## 2. Human-first / cognitive prosthetic principles

The Vault Browser must:

- **Preserve human agency.** The human decides what to open, what to mark, what to act on. The browser surfaces, ranks, and explains; it does not auto-apply.
- **Reduce orientation cost.** Wherever possible, the browser answers "where am I, what is this, why does it matter" without forcing the human to open every artifact.
- **Support return-to-context after interruption.** A human returning days, weeks, or months later should be able to re-acquire context with minimum re-derivation.
- **Keep attention-state visible.** Active, semi-active, and peripheral material are not flattened to one list.
- **Support cognitive distance through zones.** Use `active`, `semi_active`, `peripheral` (and consistent zone language from `docs/HUMAN-FLOWS.md` / topology docs) as a stable cognitive-distance overlay. Zone is not maturity, not lifecycle state, and not folder.
- **Expose uncertainty and review posture.** Trust, review state, and health are first-class signals. Unreviewed and degraded material must not look identical to confirmed material.
- **Separate read, suggest, and write paths.** Browsing, proposing, and committing are different action classes. They are never collapsed into one click.
- **Avoid hidden automation.** Nothing happens to vault content because the human navigated to it. The browser may emit traces; it does not emit governed writes by being opened.
- **Prefer reversible and inspectable flows.** Every browser-initiated action is either read-only, UI-only, or routed through governed execution with a receipt.
- **Stay vault-driven.** Markdown/frontmatter is the human control surface. The browser reflects the vault; the vault is not reflected back into authority from the browser.

## 3. Relationship to system layers

The Vault Browser is a projection layer. It is not authority. Its relationship to the rest of the system is:

- **Vault / Markdown** is the human control surface and source of truth for human-authored content. The browser reads from it and surfaces its state. (`docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md`, `docs/FRONTMATTER.md`, `docs/CORE_CONTRACT.md`.)
- **Stores / DB / indexes** are machine mirrors. The browser may read from them for orientation, health, activity, and ranking, but they are never described as the authoritative artifact. (`docs/CONCEPTS/MIRROR_RECEIPT_DECISION.md`, `docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md`.)
- **Companion UI** is the human interaction surface that hosts the browser. The browser is one Companion UI surface among several (Workspace, Panel, Canvas, Chat). It is bounded by `docs/COMPANION_UI_PRODUCT_SPEC.md` and `companion-ui/docs/PANEL_COMPANION_UI_CONTRACT.md`.
- **Agent Memory** is governed, non-authoritative unless promoted under policy. The browser may surface agent-derived signals (proposals, candidate relations, candidate resurfacing) but must mark them as such. (`docs/AGENT_MEMORY/README.md`, `docs/CONCEPTS/AGENT_MEMORY_AND_KNOWLEDGE_CONTRACT.md`.)
- **Contextualization Layer** provides artifact-class, use-right, and context framing. The browser respects these boundaries when projecting artifacts. (`docs/CONTEXTUALIZATION_LAYER/README.md`.)
- **Governance / authority boundary** decides what is read, what is bounded write, and what is governance write. The browser renders the server-declared classification of each action; it does not classify locally. (`docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md`, `AGENTS.md` for builder governance.)
- **Events / outbox / receipts** are the traceability mechanism. The browser surfaces receipts when available; it does not invent a parallel record. (`docs/EVENTS.md`, `docs/CONCEPTS/RECEIPT_TRACE_ACCOUNTABILITY_CONTRACT.md`.)

The browser is a **read-and-orient** layer with explicit, narrow escape hatches into governed action. It is not allowed to become the place where store state becomes authoritative or where LLM output mutates notes.

## 4. Core concepts

The Vault Browser is defined by nine concepts. Implementations may extend them, but must not collapse them.

### 4.1 VaultArtifact

A durable artifact visible through the browser.

Required conceptual fields:

- `uuid` — artifact identity (frontmatter-rooted where applicable, see `docs/CONCEPTS/ARTIFACT_MODEL_AND_LIFECYCLES.md`)
- `path` — vault-relative path (POSIX)
- `title` — human-legible title (frontmatter `title` preferred, filename fallback)
- `kind` — artifact class (human note, companion note, attachment, system-surface artifact)
- `zone` — cognitive-distance overlay (`active`, `semi_active`, `peripheral`); see §2
- `review_state` — review posture (`docs/CONCEPTS/STATE_AXES_CONTRACT.md`)
- `trust` — trust tier (`assert` / `suggest` / `apply` per `docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md`)
- `origin` — provenance class (human-authored, agent-proposed, imported, mirrored)
- `source_ref` — pointer to the canonical source artifact when applicable (`docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md`)
- `created`, `updated` — ISO-8601 timestamps; UTC timestamp values emitted by the browser API are normalized to `Z`

The artifact's authoritative state is in Markdown/frontmatter where it exists. The browser may carry projection fields beyond this list, but every projection must be reconstructible from vault + governed mirrors.

Current topology/zone authority decision (#1488): browser runtime reads are active-vault only. `zone` is frontmatter-preferred, with the first vault-relative path segment used only as deterministic fallback when frontmatter `zone` is absent. The path-derived fallback is a browser projection, not durable topology authority and not a semantic ranking source.

Future topology-derived artifact fields must be additive to the current `zone` field unless a later owner decision changes the schema explicitly. They must not overwrite frontmatter `zone`, mutate vault metadata, or silently redefine artifact state. Any such projection must expose:

- `source` or equivalent configured topology source reference;
- `authority_role` or equivalent role such as durable vault metadata, runtime projection, generated mirror, or unavailable;
- `provenance` pointing to the frontmatter key, vault-relative path, topology registry entry, receipt, or mirror record used;
- `degradation` or equivalent unavailable/stale/conflict/missing-source state.

When the topology source is unavailable or conflicting, the browser must degrade visibly to the current frontmatter/path posture. It must not fabricate a topology-derived zone, silently prefer a mirror, or use topology data as hidden authority over lifecycle, review state, trust, maturity, or folder identity.

Shipped (#1473 via #1554/#1555): the existing frontmatter-preferred/path-derived `zone` now carries this envelope as additive metadata — `zone_source` (`frontmatter.zone` | `vault_path_segment`), `zone_authority_role` (`durable_vault_metadata` | `runtime_projection` | `unavailable`), `zone_provenance`, and `zone_degradation` (`none` | `frontmatter_absent` | `frontmatter_invalid`). The Vault Browser UI surfaces this so a durable, frontmatter-authored zone is visibly distinguishable from a path-derived runtime projection, and a degraded zone exposes its provenance/degradation. The envelope describes the **current** source only; a genuinely new topology source (registry/graph/semantic neighborhood) remains future per #1488.

### 4.2 VaultView

A named projection over artifacts. Examples (capability map only; not all are MLP):

- `files` — file/folder enumeration (MLP-shaped)
- `artifacts` — typed artifact listing with metadata
- `review_queue` — artifacts in `needs_review` or equivalent posture
- `timeline` — chronological activity
- `graph` — relation-driven view (future, secondary)
- `source` / `evidence` — source artifact / citation view
- `agent_activity` — receipts and proposals view

Views are explicit and named. A view is never silently constructed by ranking heuristics.

### 4.3 VaultQuery

A structured, observable browsing/query contract.

Supported filter dimensions (capability map; subset shipped per MLP):

- text / path / title
- `kind`
- `zone`
- `review_state`
- `trust`
- `origin`
- `source_ref`
- `created` / `updated` range
- `health` state
- relation type
- receipt state

Ranking, when used, must be **explicit and observable**: the browser must be able to show which signals contributed to a result's position. Implicit semantic ranking without surfaced signals is out of scope. Deterministic filters (text, path, title, and parsed body text) are preferred and required as the default.

Artifact-scoped Find may rank related artifacts only when the response surfaces the contributing
signals and their weights/provenance. Current deterministic signals include vault wikilinks,
frontmatter tags, frontmatter/source references, and shared zone; these are not semantic/vector
neighborhoods.

### 4.4 VaultRelation

A relation between two artifacts.

Canonical relation types (capability map):

- `links_to`
- `cites`
- `derives_from`
- `companion_of`
- `belongs_to_project`
- `supersedes`
- `duplicates`
- `contradicts`
- `mentions`

Inferred or agent-proposed relations are **not equivalent** to human-confirmed relations. Implementations must mark provenance on each relation. Relation projections are read-only in the browser; promotion to durable vault-visible relations is a governance write (see §4.7).

### 4.5 VaultActivity

Time- and event-shaped facts needed for orientation.

Canonical activity kinds (capability map):

- `created`
- `edited`
- `reviewed`
- `indexed`
- `agent_proposed`
- `agent_blocked`
- `archived`
- `resurfaced`

Each activity entry should carry, when available: actor, timestamp, `trace_id` / `receipt_id`. Activity is a projection over the outbox/events stream (`docs/EVENTS.md`) and governed receipts; it is not a separate event source.

### 4.6 VaultHealth

Validation, decay, and degradation signals.

Canonical health classes (capability map):

- `frontmatter_valid`
- `missing_required_fields`
- `broken_links`
- `stale_summary`
- `stale_index`
- `unreviewed_generated_content`
- `trust_conflict`
- `blocked_write_state`

Health is descriptive; the browser surfaces it. It does not auto-repair from health signals.

### 4.7 VaultAction

A typed, governed action initiated from the browser.

Required fields per action:

- `id`
- `label` (human-legible)
- `scope` (artifact / selection / view)
- `mode` (see below)
- `requires_confirmation` (bool)
- `requires_receipt` (bool)
- `blocked_reason` or `disabled_reason` when not available

Required action modes (boundary contract):

- `read_only` — no state change anywhere (open, peek, copy path, find related)
- `ui_only` — local Companion UI state only (toggle panel, expand row, change view)
- `bounded_system_write` — governed system-side state change with a receipt (mark indexed, queue for review)
- `governance_write` — change that crosses an authority boundary (alter review posture, alter trust, promote a relation, change lifecycle state) and must be routed through governed execution
- `agent_proposal` — surfaces an agent suggestion; never auto-applied
- `blocked` — currently unavailable; must include `blocked_reason`

The browser **renders the server-declared mode**. It does not reclassify modes locally. Body edits, governance edits, and agent proposals must never collapse into a single flow.

### 4.8 VaultProposal

An agent- or system-derived suggestion that may be shown in the browser but is never silently applied.

Canonical proposal kinds (capability map):

- `metadata_fix`
- `summary_update`
- `relation_add`
- `archive_candidate`
- `resurfacing`
- `duplicate_merge`

Required fields:

- `reason` (human-legible explanation)
- `evidence_refs` (pointers into artifacts / activity / health)
- `confidence` (when used; must be surfaced, not hidden)
- `status` (proposed / accepted / rejected / withdrawn)
- review posture (confirmed-by-human or not)

Proposals are a distinct artifact class from artifacts and from relations. They are subject to `docs/CONCEPTS/AGENT_MEMORY_AND_KNOWLEDGE_CONTRACT.md` and the trust contract.

### 4.9 VaultReceipt

A traceable record of a governed / system action over an artifact.

Required fields:

- `receipt_id`
- `action_id`
- `artifact_uuid` and/or `path`
- `requested_by` (human or agent)
- `approved_by` (human, where required)
- `trace_id`
- `status` (`ok`, `failure`, `degraded`)
- `timestamp`

Receipts are surfaced read-only in the browser. The browser does not author receipts; receipts come from governed execution (`docs/CONCEPTS/RECEIPT_TRACE_ACCOUNTABILITY_CONTRACT.md`, `docs/EVENTS.md`).

Current bounded implementation note (#1279, refined by #1489): the Vault Browser may populate
per-artifact receipt rows from an explicit read-only projection over governed outbox/event records
that already carry receipt/accountability semantics, such as `promotion.transition.applied`,
`panel.action.logged`, and `panel.action.blocked`. This projection is the current implementation of
the v1 receipt query model for browser consumers, not a parallel receipt authority, not an arbitrary
event scan, and not an ObjectStore-derived authority surface. It must remain batch-oriented over the
notes returned by a browser load. If no outbox/event receipt source is available, the per-note
`receipts` key is omitted so the inspector renders `data-receipt-state="unavailable"` honestly.

The receipt-source traversal reads complete PostgreSQL history through a read-only server cursor
in bounded batches, followed by incremental JSONL records under the existing shared read lock
(#5940). Selected-note UUID/path matching and receipt-ID de-duplication happen during traversal.
All matching receipt history and chronological order are preserved; this is not a row cap or a
tail window. Source memory scales with the batch/current record and retained matching projection,
rather than the complete outbox. A configured database that fails before or during traversal makes
the receipt projection unavailable even when JSONL is readable. Malformed JSONL remains a refusal,
and a complete final record without a newline is read without repair. Neither receipt source nor
vault content is mutated by these reads. This bound does not establish a response-time bound or
identify a single cause of a live host memory failure.

Current UI detail implementation note (#1284): receipt rows may expand/collapse locally in the
inspector to reveal read-only receipt details. The expanded detail displays available VaultReceipt
fields and must not contain action buttons, forms, authoring controls, or server mutation hooks.

## 5. Capability boundaries

The Vault Browser must keep the following capabilities **separate**:

- **Browsing** — enumerating, filtering, ranking, and visually presenting artifacts.
- **Find** — artifact-scoped related-artifact lookup with visible ranking/provenance signals.
- **Retrieval** — answering a content/context question with ranked evidence (`docs/RETRIEVAL.md`).
- **Orientation** — surfacing "what is this, why does it matter, where did it come from, what state is it in" for a specific artifact.
- **Resurfacing** — bringing forgotten or dormant material back into attention under policy (`docs/CONCEPTS/SALIENCE_AND_ATTENTIONAL_RELEVANCE_CONTRACT.md`, `companion-ui/docs/RESURFACING_HEURISTICS.md`).
- **Editing body content** — owned by Canvas / governed write paths, not by the browser.
- **Governance changes** — review-state / trust / lifecycle changes, routed through governed execution.
- **Agent proposals** — surfaced via `VaultProposal`, never auto-applied.

A Vault Browser implementation may compose with these capabilities, but must not collapse them into a single action.

Current Find implementation note (#1282): `find_related` calls the read-only
`GET /api/companion/vault-related` endpoint with `note_path` and/or `artifact_uuid` scope.
The endpoint is separate from `/search`, which remains text/vector search. Results carry
`data_mode="read_only"`, `ranking_score`, and `ranking_signals` with signal, value, weight, and
provenance so ordering is inspectable.

## 6. MLP v0 boundary

The current shipped browser, referred to as **Vault Browser MLP v0**, is the baseline this contract aligns to. It is intentionally narrow.

Vault Browser MLP v0 provides:

- read-only enumeration of Markdown notes in the active vault — the vault the
  human has **selected**. A configured `VAULT_ROOT` is no longer silently read
  as the active vault: with nothing selected the endpoint returns the
  `vault_selection_required` picker state (200), never a note list (#2309 /
  Option-2, 2026-06-20). Selecting an existing directory makes it readable even
  before it is fully initialized; writes/permissions still require an
  initialized vault.
  - **No-vault front door — "Choose a vault" overlay (#2564, part of #2561).**
    The `vault_selection_required` surface is rendered in the *same graphical
    idiom as the note Browse-vault overlay*: a titled overlay, a focused filter
    that only filters the visible list, clean clickable rows, and a footer
    count. The server-declared configured vault is the **pinned first row**
    (badged "configured"); the server-declared recents follow as clickable rows
    (name + a read-only mono path shown for confidence + a quiet last-opened
    time); a **"Browse for a vault folder…"** entry row sits last and switches
    the same overlay to **filesystem (folder-browser) mode** (#2565 / Ask 3b,
    delivered). **Selection is always a visual row click —
    never a typed path.** The filter input narrows the visible list only; it is
    never a path-to-select field. First-run / no-recents is never an empty
    labelled region — the pinned configured row plus the Browse row are the
    whole surface. Operator affordances (Reload, Open settings folder) live
    behind the overlay's ⓘ / Operator drawer, off the front door; the
    machine-Role select and typed path fields are removed from the cold picker
    (Role folds into the Ask-3b "Initialize here" confirm; typed-path chrome is
    retired everywhere — the loaded-note in-app switch reuses this same overlay,
    #2590). The overlay dispatches the existing `vault.select` action —
    with one bounded exception: when the picker is shown with
    `reason="uninitialized"` (a selected-but-uninitialized vault), it also renders
    a single **"Initialize this vault"** affordance (`data-intent="vault.initialize"`
    on the configured path, reusing the existing initialize authority incl. the
    #2518 409-confirm round-trip) so that state is not a dead end; no Role/typed-path
    chrome is reintroduced. Surfacing the `uninitialized` response from write-boundary
    client handlers into this picker is tracked separately (write-routing follow-up).
    Vault resolution/identity stays server-declared; the UI performs no classification.
  - **Filesystem folder-browser mode (#2565, part of #2561).** Clicking
    "Browse for a vault folder…" switches the **same overlay** to a visual folder
    browser in the **same graphical idiom** (one graphical language): a
    **clickable breadcrumb** of the current path (click a segment to go up —
    never type), a filter that only narrows the **current folder's** visible
    entries, clean clickable **folder rows**, and a footer count. A folder the
    server detects as a vault carries a **vault-green badge** + an **"Open"**
    affordance (the existing `vault.select`); a non-vault folder offers
    **"Initialize a vault here"** (the existing `vault.initialize`, reusing the
    #2518 409-confirm round-trip). **There is never a path-to-select field** —
    navigation is folder-row + breadcrumb clicks. This makes **first-run work**:
    a fresh install (`no_vault_bound`, `configured_vault_root: null`, empty
    recents) binds a vault entirely visually via Browse → navigate →
    Open/Initialize, closing the P1 dead-end where the cold picker had no
    configured row, no recents, and an inert Browse. The folder rows are rendered
    client-side from the **server-declared** browse listing; `is_vault` is the
    endpoint's verdict, the UI only renders it (no client-side classification).
  - **Folder-enumeration endpoint — `GET /api/companion/vault/browse` (#2565).**
    A read-only directory-listing surface owned by the runtime
    (`app/api/routes/companion.py`). For a directory it returns the current
    resolved `path`, the confining `base`, a base-confined `breadcrumb` of
    clickable segments, the immediate **subdirectories** (`entries`: each `name`,
    absolute `path`, and a server-declared `is_vault` flag — **folders only;
    files are never listed**), the `parent` directory when still within the base
    (`null` at the base — the base is the floor), an `is_vault` flag for the
    target itself, and a `truncated` flag when the entry cap is reached.
    **Vault detection** reuses the runtime's own `is_vault_root` marker
    (`settings/vault.md` — the same marker `validate_vault`/`vault.select`
    require), so the UI's "Open vs Initialize" verdict matches what selecting the
    folder will actually do; it does not re-derive identity. **Path-safety model
    (path-injection surface):** browsing is confined to a configurable **base
    root** — `VAULT_BROWSE_ROOT` env, else the configured vault's **parent**
    directory, else the **filesystem root (`/`)** so a fresh install (no
    `VAULT_BROWSE_ROOT`, no configured vault) can navigate to wherever host
    vaults are mounted instead of dead-ending at a narrow base; operators narrow
    the surface by setting `VAULT_BROWSE_ROOT`. Every requested path is resolved to its
    **realpath** (collapsing `..` and following symlinks) and must be the base or
    a descendant; anything that escapes — `..` traversal, an absolute path
    outside the base, or a **symlink whose realpath target escapes** the base —
    is rejected with **400**, and nothing outside the base is ever listed. A
    **symlink loop** (which makes `Path.resolve()` raise `RuntimeError`, not
    `OSError`) is handled the same way — a 400 when navigated into, skipped when
    encountered as a child — never a 500. The
    number of entries is capped (`VAULT_BROWSE_MAX_ENTRIES`, default 1000). This
    is single-user / trusted-LAN per project posture, but the endpoint is still
    containment-safe, not an arbitrary-filesystem read. The endpoint is read-only
    (it lists; it never selects, initializes, or mutates — those stay on the
    existing `vault.select` / `vault.initialize` authority) and is loopback /
    API-key gated like the other vault-mutation-adjacent routes.
- a `read_only: true` invariant on the browser endpoint
- active vault/channel identity in the response payload (`vault_identity`, `identity_available`)
- deterministic case-insensitive literal path/title/parsed-body filtering via a single `q` parameter; body matching excludes the parsed frontmatter block so arbitrary metadata is not a hidden search surface
- selecting a note loads it into the Companion workspace (read path only)
- exclusion of files outside the vault root
- explicit empty / error / identity-unavailable UI states with stable test IDs
- Identity availability is independent of listing degradation: an unresolved-identity
  notice accompanies a partial-list or connection-error notice without hiding it.
  Healthy partial-list rows remain browsable; the identity notice appears exactly once.
- no mutation path from the browser surface; non-GET methods are rejected

Vault Browser MLP v0 explicitly does **not** provide:

- metadata-aware filters beyond text/path/title/parsed-body text
- artifact inspector
- relation, activity, health, or receipt projections
- semantic / vector ranking
- governed actions, agent proposals, or receipts in-line
- graph, timeline, or saved views

MLP v0 is the stable contractual floor for later capability work. Subsequent slices add capabilities by extending the projection contract, not by altering MLP v0's invariants.

## 7. Future capability map

The following are **enabled but not implemented** by this contract. Each will be governed by a later issue/slice and is out of scope for #1251/#1252:

- metadata filters (kind, zone, review_state, trust, origin, source_ref)
- artifact inspector (metadata + provenance + health side panel)
- saved views
- review queue view
- timeline view
- relation / graph browsing
- semantic neighborhoods
- source / evidence browser
- agent activity / receipt explorer
- review campaigns
- resurfacing candidates view
- duplicate / contradiction detection surfaces
- long-term project resurrection workflow
- bulk operations with guardrails

These map onto the concepts in §4 and the capability boundaries in §5. None of them justify weakening the MLP boundary in §6.

## 8. Non-goals and anti-patterns

The Vault Browser is explicitly **not**:

- a DB-first browser (the vault and Markdown/frontmatter remain the human control surface)
- a replacement for Vault/Markdown authority
- a hidden automation surface (navigation never silently triggers governed writes)
- a graph-first UI (graph is one optional future view, not the primary navigation model)
- a generic Obsidian clone (the goal is governed cognitive prosthesis, not a re-implementation of a file explorer)
- a place where AI suggestions mutate notes directly (no LLM-mediated mutation without governance, guardrails, and receipts)
- a place where body edits, governance edits, and agent proposals are collapsed into one flow

Anti-patterns to refuse in implementation:

- treating store/DB state as authoritative when the vault disagrees
- collapsing `read_only`, `ui_only`, and `bounded_system_write` into a single "click"
- inventing a parallel receipt or activity record outside the governed event/outbox stream
- ranking without surfaced signals
- silently expanding scope from "browse" to "act"

## 9. Degraded / blocked / error states

Every Vault Browser implementation must define behavior for the following classes:

- **vault identity unavailable** — `identity_available: false`; browser must distinguish this from "empty"
- **artifact metadata invalid** — the artifact is surfaced with explicit invalid-metadata health, not hidden
- **frontmatter missing / invalid** — same: surfaced with health, not silently corrected
- **WriteGuard blocked / safe_mode / degraded / unhealthy** — actions are rendered with `mode=blocked` and a `blocked_reason`
- **receipt source unavailable** — receipts are absent rather than fabricated
- **relation index unavailable** — relation projections degrade explicitly (empty + reason), not silently
- **topology source unavailable** — topology-derived fields are omitted or marked degraded; the browser falls back to frontmatter-preferred/path-derived zone projection
- **no matches** — distinct from "no notes"
- **API error** — distinct from "empty" and "identity unavailable"

The browser surface must make degradation legible. Silent degradation is a contract violation.

## 10. Implementation and test guidance

For future implementation issues, this contract requires:

- The server/runtime owns vault enumeration and metadata normalization. Clients render server-declared state and server-declared action modes.
- Deterministic filters (text/path/title/parsed body text) are the default. Any added ranking must surface its signals.
- Topology-derived ordering, overlays, or filters require surfaced source, authority role, provenance, degradation state, and ranking/filter signals. Until those fields exist, topology-derived zones are explanatory metadata only.
- The browser endpoint must remain read-only in the HTTP sense at the MLP v0 boundary (no mutating verbs accepted on the browser route).
- UI states (`empty`, `error`, `identity-unavailable`, future `degraded`/`blocked`) must have stable test IDs / data attributes so contract tests can assert them.
- Read-only contract tests must assert that calling the browser endpoint does not mutate any vault file.
- Receipt tests must exercise the production endpoint with complete large-source traversal,
  selected-page aggregation, concurrent readers, unavailable/malformed sources, and unchanged
  source bytes, modification times and modes. Returned matching history remains uncapped.
- Docs must be updated in the same change as shipped behavior changes (per `AGENTS.md` required rules).
- New event types are not expected for browser work. If a future slice introduces one, `docs/EVENTS.md` must be updated in the same change (per `docs/CONCEPTS/EVENT_COMPATIBILITY_CONTRACT.md`).

## 11. Relationship to current shipped behavior

The currently shipped Companion UI vault browser (from #1225 / PR #1239 and follow-ups) is the canonical realization of `Vault Browser MLP v0` as defined in §6. Alignment work for that baseline is tracked under #1252. Subsequent slices that introduce metadata, inspector, governed action, or receipt behavior extend this contract without weakening §6 or §8.

**#1253 (normalized metadata read model):** The vault browser API response now includes normalized artifact metadata per note: `uuid`, `kind`, `zone` (frontmatter-preferred, path-derived fallback), `review_state`, `trust`, `origin`, `source_ref`, `created`, `updated`, `frontmatter_valid`, and `missing_required_fields`. Frontmatter is parsed server-side; clients never receive raw YAML. Missing or invalid frontmatter surfaces as explicit health state (`frontmatter_valid: false`), not a crash. Basic metadata badges (`kind`, `review_state`, `trust`) and health warnings render in the browser list view when present. This is an enabling change for §4.1 (`VaultArtifact` fields) without introducing filters (§4.3), inspector (§4.4+), or actions (§4.7) — those remain in subsequent slices.

**#1488 (topology authority/runtime decision):** Runtime Vault Browser reads remain active-vault only. The current browser `zone` source order is frontmatter `zone` first, then first vault-relative path segment as deterministic fallback. No topology registry, graph projection, multi-vault selector, or semantic neighborhood source is authoritative for browser reads. Future topology-derived fields must carry source, authority role, provenance, and degradation behavior; they may not overwrite frontmatter `zone`, mutate vault metadata, or influence ordering/overlays/filters unless a bounded implementation issue surfaces the contributing topology signals and tests the degradation path. On the strength of this decision, #1473 was rewritten into a parent validation hub and split into bounded children #1554/#1555 (delivered — see the #1473 entry below); a genuinely new topology source (registry/graph/semantic) remains deferred.

**#1473 (topology-aware zone projection — self-describing zone):** Delivered via #1554 (PR #1558) and #1555 (PR #1561). The Vault Browser `zone` projection is now self-describing under the #1488 envelope without introducing a new topology source. The API emits, additive to the existing `zone` value, `zone_source` (`frontmatter.zone` | `vault_path_segment`), `zone_authority_role` (`durable_vault_metadata` | `runtime_projection` | `unavailable`), `zone_provenance`, and `zone_degradation` (`none` | `frontmatter_absent` | `frontmatter_invalid`); malformed frontmatter degrades to the path posture (`frontmatter_invalid`) and never fabricates a zone. The Companion UI artifact inspector surfaces these signals (`data-zone-authority-role`, a visible `frontmatter` vs `derived from path` affordance, and an inspectable `workspace-vault-browser-inspector-zone-provenance` detail for degraded zones), reading the server envelope verbatim with no client-side authority re-derivation. The existing `zone` value, zone filter contract (§4.3), and `zone` frontmatter schema are unchanged, and no zone-based ordering/overlay or semantic ranking was introduced. Realizes the §4.1 envelope for the current frontmatter/path source; new topology sources stay deferred per #1488.

**#1469 (metadata timestamp serialization):** The vault browser metadata read model now normalizes `created` and `updated` timestamp output server-side. YAML-parsed datetime values and quoted ISO strings that carry UTC as `Z` or `+00:00` are accepted without client parsing and emitted in the browser API payload with UTC normalized to `Z`. Plain date values remain date strings, invalid timestamp strings are preserved as existing string metadata rather than rejected, malformed YAML/frontmatter health behavior remains unchanged, and vault frontmatter is not rewritten on read.

**#1254 (deterministic metadata filters and badges):** The vault browser API now accepts deterministic server-side filter query params: `kind`, `zone`, `review_state`, `trust` (each multi-value, e.g. `?kind=human_note&kind=companion_note`). Active filters are returned in `active_filters` and composed with the existing `q` text search (AND semantics). Notes with a missing field value for an active filter are excluded. Filter chips are rendered in the Companion UI with `data-testid="vault-browser-filter-chip"`, `data-key`, `data-value`, `data-active` attributes. No opaque ranking or hidden heuristics. This enables §4.3 (`VaultQuery`) filter dimensions without introducing inspector, actions, or receipts.

**#1255 (read-only artifact inspector panel):** When a vault browser result matches the active workspace note, the Companion UI renders an artifact inspector panel (`data-testid="workspace-vault-browser-inspector"`). The inspector is read-only and exposes no edit or write controls. It renders: title, path, uuid (if present), kind, zone, review_state, trust, origin, source_ref, created, updated from the normalized server payload; a health section (`data-testid="workspace-vault-browser-inspector-health"`) with `data-health-state="valid|invalid"` visible unconditionally (not hidden); and separate artifact identity and vault/channel identity surfaces (`data-testid="workspace-vault-browser-inspector-artifact-identity"` and `"workspace-vault-browser-inspector-vault-identity"`). At initial delivery, links and receipts were explicit `not connected yet` placeholders; the current shipped links behavior is recorded under #1470, and the current shipped receipt behavior is recorded under #1257/#1279/#1284. Client uses only the normalized server payload — no frontmatter parsing in the client. This enables §4.4+ (inspector) without introducing VaultAction modes (§4.7) or receipt lookup (§4.8).

**#1256 (VaultAction display model):** The artifact inspector includes a `VaultAction` display strip (`data-testid="workspace-vault-browser-inspector-actions"`). Each action carries: `data-mode` (action class: `read_only`, `ui_only`, `bounded_system_write`, `governance_write`, `agent_proposal`, `blocked`), `data-affordance-status`, and optionally `data-blocked="true"` + `data-blocked-reason`, `data-disabled="true"` + `data-disabled-reason`, `data-requires-receipt="true"`, `data-requires-confirmation="true"`, and scoped endpoint metadata. Shipped initial actions: `open_note` (read_only), `copy_path` (ui_only), `find_related` (read_only, disabled with reason), `queue_review` (governance_write, initially blocked with reason + requires-receipt + requires-confirmation). The body update flow remains separate from the browser action model. This establishes the action-class boundary from §4.7 without collapsing browser actions into body editing or direct durable writes.

**#1281 (wire open_note + copy_path affordances):** Delivered by PR #1320 (2026-05-26). The `open_note` (`read_only`) and `copy_path` (`ui_only`) actions now carry `data-affordance-status="available"`. `open_note` is wired with `data-href="?note_path=<vault-relative-path>"` and `onclick="window.location.href=this.dataset.href"` — same-origin navigation, no new API endpoint, no write path. `copy_path` is wired with `data-path="<vault-relative-path>"` and `onclick="navigator.clipboard.writeText(this.dataset.path)"` — client-side only, no vault mutation. Both remain in their declared action modes; no mode classification changed. `data-*` attributes expose values for test verification without JS execution.

**#1257 (agent receipts and review posture):** The artifact inspector renders a receipt/posture section (`data-testid="workspace-vault-browser-inspector-receipts"`). Receipt state is determined from the note payload's `receipts` field: absent key → `data-receipt-state="unavailable"` (source not connected, honest placeholder); empty list → `data-receipt-state="no_receipts"` (source connected, none found); non-empty → renders each receipt row with `data-testid="vault-browser-receipt-row"`, `data-receipt-state`, `data-testid="vault-browser-receipt-id"`, and `data-testid="vault-browser-receipt-trace-id"` kept separate from artifact identity. Review posture (`data-testid="workspace-vault-browser-inspector-review-posture"`) surfaces `review_state` and `trust` from the normalized metadata with `data-review-authority="non_authoritative"` — unreviewed/inferred memory is explicitly labeled and does not become action-authorizing. No mutation controls rendered. Supported receipt states: `queued`, `applied`, `blocked`, `rejected`, `failed`. Before #1279, the API did not populate receipts and therefore rendered `unavailable` honestly.

**#1279 (per-artifact receipt source):** The vault browser API now includes a per-note `receipts` field when a receipt-supporting outbox/event source is available. The field is populated by a read-only batch projection over existing governed records keyed by artifact UUID and/or vault-relative path; it does not create a receipt table, author receipts, or introduce a browser write path. Current projected rows carry `receipt_id`, `trace_id`, `action_id`, `action_type`, `artifact_uuid`, `artifact_path`/`path`, `requested_by`, `approved_by`, `status`, `timestamp`, and UI-compatible `state`. Missing source remains the absent-key `unavailable` state; a connected source with no matches returns an empty list (`no_receipts`).

**#1547 / #1474 (agent-memory posture projection):** The vault browser API now includes a separate per-note `agent_memory_posture` field when the agent-memory review-queue source is available. The field is populated by `app.agent_memory.posture_projection.agent_memory_posture_for_artifacts`, a read-only batch projection over explicit `MemoryCandidateReviewQueue` entries keyed only by candidate `source_refs` / `derived_from` artifact references such as `note_path:<path>` and `artifact_uuid:<uuid>`. It does not parse arbitrary companion note body text, scan ObjectStore metadata, read raw events, mutate the queue, promote/reject/revise candidates, or authorize browser actions. The payload remains separate from frontmatter posture (`review_state` / `trust`) and receipt posture (`receipts`) and carries `authority="non_authoritative"`, aggregate `state`, lifecycle `counts`, and read-only item rows. The Companion UI inspector renders this in `data-testid="workspace-vault-browser-inspector-agent-memory-posture"` with `data-agent-memory-authority="non_authoritative"` and no mutation controls.

**#1284 (receipt row expand detail):** The artifact inspector receipt rows are now UI-only expandable rows. Clicking a row toggles a collapsed detail region (`data-testid="vault-browser-receipt-detail"`) that displays the available VaultReceipt fields: `receipt_id`, `trace_id`, `action_id`, `artifact_uuid`, `requested_by`, `approved_by`, `status`, and `timestamp`. The detail region is read-only and contains no `<button>`, `<form>`, server mutation hook, or receipt-authoring affordance.

**#1282 (artifact-scoped find_related):** The `find_related` VaultAction is now wired as a read-only artifact-scoped Find action, separate from Browse and from `/search` text/vector search. The UI action carries `data-mode="read_only"`, `data-api-method="GET"`, `data-api-path="/api/companion/vault-related"`, and the selected artifact scope (`data-note-path`, `data-artifact-uuid`). The endpoint accepts `note_path` and/or `artifact_uuid`, returns `read_only: true` / `data_mode: "read_only"`, and ranks related artifacts using surfaced deterministic signals such as wikilink outlinks/backlinks, shared frontmatter tags, source references, and shared zone. No write path, receipt authoring path, or hidden semantic ranking is introduced.

**#1472 (queue_review governance staging):** The `queue_review` VaultAction is now wired only to Panel governance staging, not to direct review-state mutation. When artifact scope is resolvable, the UI action carries `data-mode="governance_write"`, `data-affordance-status="available"`, `data-api-method="POST"`, `data-api-path="/api/companion/vault-browser/actions/queue-review"`, selected scope (`data-note-path`, `data-artifact-uuid` when available), `data-requires-confirmation="true"`, and `data-requires-receipt="true"`. The endpoint accepts `note_path` and/or `artifact_uuid`, resolves identity server-side from the active vault, checks WriteGuard before staging, and creates a pending Panel `ProposalStore` proposal with `action_type="note_lifecycle"` and `operation="queue_review"`. The response exposes `intent_id` / `proposal_id`, artifact id, note path, and `receipt_state="pending_intent_not_durable_receipt"`. Queue staging is not durable execution and does not create a VaultReceipt row; durable mutations and receipt-supporting events remain behind `POST /api/panel/confirm`. If scope is missing or WriteGuard blocks, no proposal is staged and no vault/frontmatter/ObjectStore mutation occurs.

**#7191 (what approval does):** Approving the staged `queue_review` proposal puts the note on the Review list (`review_return` commitment) in Companion, and the owner takes it off with Done. Staging itself still changes nothing. See `docs/COMMITMENT_SURFACING/README.md :: The Review list: queue a note, press Done (#7191)`.

**#1470 (inspector read-only links section):** The artifact inspector links placeholder is replaced by a read-only relation section (`data-testid="workspace-vault-browser-inspector-links"`). The section renders relation rows from server-declared payload data sourced from the existing `GET /api/companion/vault-related` projection for the active artifact; each rendered relation carries visible signal/provenance attributes such as `data-relation-type`, `data-provenance`, and per-signal `data-testid="vault-browser-inspector-link-signal"`. Empty relation results render `data-relation-state="empty"` and missing/degraded relation data renders `data-relation-state="unavailable"` so relation-index absence is distinct from no links. The section is read-only: it adds no forms, buttons, mutation endpoints, relation promotion, graph view, or durable relation writes.

**#1280 (wire interactive filter chip clicks):** Delivered by PR #1322 (2026-05-26). Filter chips now carry `onclick="vbToggleFilter(this)"` and `style="cursor:pointer"` — clicking an inactive chip appends its `data-key`/`data-value` to the URL query string and reloads; clicking an active chip removes it. When multiple values are active for the same dimension, each chip renders a deselect affordance (`data-testid="filter-chip-remove"` `×` span); a single active chip shows no affordance. The `handle_get` handler parses `kind`, `zone`, `review_state`, `trust` from the query string and forwards them to the vault-browser API, making active filter state bookmarkable. Server remains the authoritative filter processor; no client-side filtering is introduced. Extends §4.3 (`VaultQuery`) interactive capability without altering filter semantics.

**#1468 (bounded cursor pagination):** The vault browser API now accepts a `cursor` query parameter in addition to `limit`. Pagination is cursor-mode over deterministic lexicographic note paths after server-side enumeration and filtering; `q`, `kind`, `zone`, `review_state`, and `trust` semantics remain unchanged. The response includes a `pagination` object with `mode`, `cursor`, `next_cursor`, `page_size`, `returned_notes`, `total_filtered_notes`, `has_next`, and `has_previous`. The Companion UI renders server-declared pagination controls from that payload and forwards `cursor`/`limit` back to the API. The UI does not read the filesystem, and the endpoint remains read-only.

**#1471 (UI-only multi-note selection substrate) — REMOVED by #2526 (PR #2529, 2026-06-25):** This substrate previously added a per-row selection checkbox (`data-testid="workspace-vault-browser-selection-toggle"`), row-level `data-selected` state, and a local selected-count summary (`data-testid="workspace-vault-browser-selection-summary"`), all classified `ui_only`. It is now removed: no action was ever wired to it (toggling only updated DOM/selected-count state and never navigated, called the server, created receipts, persisted state, or introduced bulk review/trust/edit actions), so it was dead UI carrying no capability and was flagged in a live operator review. The browser list no longer renders the selection checkbox, the `data-selected` row attribute, or the selected-count summary; note opening remains the separate read-only row link. A future bulk-action capability that genuinely needs multi-select must re-introduce the substrate together with the action it serves (not as a standalone `ui_only` affordance).

**#1283 (visually distinguish companion vs human notes):** Delivered by PR #1323 (2026-05-26). Browser list rows with `kind=companion_note` carry three additional attributes: `data-companion="true"`, `data-kind="companion_note"`, and CSS class `vault-browser-row--companion`. The kind match uses an exact frozenset lookup (`_COMPANION_KINDS = frozenset({"companion_note"})`) — no substring heuristics. The inspector panel similarly carries these attributes when the active note is a companion. Human note rows carry none of these attributes. No new kind classification is introduced; the treatment is driven entirely by the server-declared `kind` field from the normalized metadata payload. Extends §4.1 (`VaultArtifact`) visual treatment without altering companion note semantics or introducing new API fields.

**#1288 (persistent left-pane Vault Browser navigation):** Delivered by PR #1324 (2026-05-26). The workspace layout shifts from a two-column (note + agent-rail) to a three-column grid (`280px left-pane | 1fr center | 320px right`). The vault browser moves from the collapsible agent-rail `<details>` into a persistent `<nav class="vault-browser-left-pane" data-testid="workspace-vault-browser-left-pane" data-region="vault-browser-pane">` element. The `workspace-layout--three-col` CSS class enables the grid; at ≤899px viewports the class collapses to `grid-template-columns: 1fr` and hides the left pane (`display: none`) so the center note pane retains full width. Browser entry links remain same-origin relative `/?note_path=…` paths — no absolute external URLs. The vault browser is removed from the agent-rail; the agent-rail retains Canvas/Panel/agent controls only. No graph view, timeline, saved views, inspector, or other out-of-scope capabilities are added. UAT confirmed: left pane renders vault browser outline and note selection navigates in the central pane. Satisfies `VAULT_BROWSER_UI_REQUIREMENTS.md § R2` (persistent left-pane target) and `§ R4` (selection reliability).

**#2590 (loaded-note vault switch reuses the Choose-a-vault overlay):** Part of #2561. The loaded-note vault surface (the "V" vault chip on a loaded note) previously rendered the old foreign-form drawer — typed "Open existing vault" / "Create/init vault" path fields, a machine-Role select, Initialize / Reload, plus the scoped-settings editor. That violated the same two rules #2564 fixed for first contact (no typed paths; one graphical language) and conflated vault *switching* with vault *settings*. This slice separates the two concerns by **reuse, not rebuild**: the "V" chip now opens the **same `_render_vault_selection_required_section` Choose-a-vault overlay** (delivered for the first-contact picker by #2564/#2565/#2572), hosted as a hidden reveal (`data-testid="vault-switch-host"`) over the loaded note — same titled overlay, same visible-list filter, same clickable rows, same Browse-for-a-folder filesystem mode over `GET /api/companion/vault/browse`, same operator ⓘ drawer, and the **same `_render_vault_picker_script` controller** (it dispatches the existing `vault.select` / `vault.initialize` authorities, incl. the #2518 409-confirm). The ONE new render-side piece is a small `_vault_switch_payload(fields)` data-shaper that builds the payload the overlay already consumes (a neutral `reason="switch"`, switch copy from the server-declared `runtime_vault_name`); it adds no browser, controller, or endpoint, and fabricates no path — switching is always a visual row/Browse click, never a typed path or a Role select. The scoped vault **settings** (the `enableVaultWatcher` / `allowWritesToVault` / `allowSharedSettingsEdits` / `allowLocalSettingsEdits` flags, handoff/assets folder fields, Save) relocate to a new **"vault" section of the Settings drawer** (a server-write surface, `data-authority="server-write"`); the existing `vault.settings.write` controller (`vault_settings_panel_script`) stays the single owner of that write and the #2518 confirm guard — only its mount point moved. Reload / "Open settings folder" / Role are reached behind the overlay's ⓘ / Operator drawer / the init confirm, not the front of the switch. Vault resolution/identity stay server-declared; no new authority. Multi-vault active switching remains future (#2566 / #2143). See `docs/SYSTEM_ENTRY_POINT/SETTINGS_DRAWER.md` for the relocated settings section.
