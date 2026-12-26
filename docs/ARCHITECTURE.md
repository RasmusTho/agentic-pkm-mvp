State: SoT v5.5 Reality-MVP baseline locked (watcher safety, panel action provenance, and concurrency hardening); v5.6 delivery line closed; v6.0 seams baseline shipped at capability-seam level (closed capability spec directories plus minimal orientation/resurfacing/commitment-domain/context-dimensions runtimes and read-only Chat cognition scaffold); broader v6.0 target-state runtime work is v6.1+. Post-v5.6 follow-ups are tracked separately for LangGraph/Reasoning expansion, Orchestrator V2 hardening, A2A/MCP lifecycle cleanup, and local verification hardening.
Doc role: Core SoT
Authority: Active runtime architecture source of truth for the current baseline and runtime contracts; wins over roadmap and historical references on current-state questions.
Owner: Runtime / architecture SoT
Temporal class: operational
Review cadence: event-driven
Source of truth: mixed
Last reviewed: 2026-10-10 (receipt-source read projection statement only; the Model Access row retains its 2026-10-08 review, the Chat / Deep Agents canvas-classifier entry its 2026-10-05 review, and other sections their prior section-specific verification)
Last verified against: docs/STATUS.md, docs/ROADMAP.md, docs/OPERATIONS.md, docs/HUMAN-FLOWS.md, docs/CONTEXTUAL_RELEVANCE_ENGINE/README.md, docs/CONCEPTS/MOMENT_ARTIFACT_CONTRACT.md, docs/CONCEPTS/RELEVANCE_EVALUATOR_CONTRACT.md, docs/CONCEPTS/REACHOUT_AND_SCARCITY_GATE_CONTRACT.md, docs/plans/CONTEXTUAL_RELEVANCE_ENGINE.md, app/relevance/evaluator.py, app/relevance/materialization.py, app/relevance/now_surface.py, companion-ui/companion-app/companion_ui/workspace/now_surface.py, tests/relevance/test_vault_native_moments.py, merged PRs #1948/#1977/#2092/#2097/#2098/#2133, docker-compose.yaml, docs/architecture/system-context-overlay.md, docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md, docs/deployment/profiles/TARS_PROXMOX.md, docs/ENVIRONMENTS.md, docs/RELEASE_CHANNELS/README.md, config/platform/product_tars_channel_topology.v1.schema.json, app/ops/product_tars_channel_topology.py, and Issue #5237 repository reconciliation on 2026-08-31. The Model Access current-state entry was additionally checked against ADR-0066, docs/LLM_ROUTING.md, Issues #5619 and #5688, PR #5638, app/model_access/router.py, app/model_access/codex_remote_transport.py, app/model_access/executor_network_policy.py, llm_contract, and focused Model Access tests on 2026-09-27; this is repository evidence only, with no host activation. This review stamp does not cover later doc changes unless those changes are named by their own review/verification evidence. The canvas-classifier entry was additionally checked against Issue #5767, `app/components/llm/intent_classifier.py`, `app/api/routes/canvas.py`, `docs/LLM_ROUTING.md` and `tests/components/llm/test_intent_classifier_typesafe.py` on 2026-10-05; fake-provider repository evidence only, with actual Product development acceptance and runtime activation unverified.

Last verified against (Product model portal repository integration): Issue #5820, synchronized candidate `5db5b10653f1969739ff2f9d2b2d5dc71692853b`, `docs/LLM_ROUTING.md`, `app/components/llm/fabric.py`, `app/model_access/codex_remote_transport.py`, `app/index/embedding_identity.py`, and the focused Product routing/indexing suite (214 passed, 2 PostgreSQL-dependent skipped), Ruff, `mypy app` (1,050 source files), settings validation, and relevant architecture tests on 2026-10-08. This is repository-only evidence; no live Mac host route, provider call, satellite profile, or release-channel activation is verified.

Last verified against (receipt-source read projections): Issue #5940, `app/receipts/outbox_sources.py`, `app/services/outbox.py`, `app/receipts/artifact_receipts.py`, `app/receipts/promotion_receipts.py`, `app/agent_memory/recall_retrieval.py`, and the receipt/Browser/recall/shared-consumer suite (369 passed), including the 352,539-row fake-DB and large real-JSONL production callsite fixture, on 2026-10-10. Repository evidence only; live PostgreSQL/resource behavior and OOM attribution remain unverified here.

# Architecture — SoT v5.5 Reality-MVP baseline (v5.6 delivered, v6.0 seams shipped)

This document is the active architecture source of truth for the SoT v5.5 Reality-MVP baseline and the place where current runtime contracts are defined.

> This document owns *how the runtime is wired*. It does **not** own *why the system exists* — that is [`COGNITIVE_PROSTHESIS_CHARTER.md`](COGNITIVE_PROSTHESIS_CHARTER.md) (purpose plus the Cognitive Maintenance / Expansion model) and [`HUMAN-FLOWS.md`](HUMAN-FLOWS.md) (the human functions), which win on intent. Read the charter first: every runtime surface below exists to serve a stage of the cognitive arc (Capture → Understand → Enhance → Decide → Act → Reflect). Most *Cognitive Expansion* surfaces are deliberately pre-positioned behind activation gates rather than live today — `docs/STATUS.md` carries their current activation status.

Forward-looking plan lives in `docs/ROADMAP.md`. Historical snapshots are no longer retained as live repo files; use git history for removed background material. If a roadmap document conflicts with this document on current-state runtime architecture, this document wins.

## Target-State Architecture Reference

`docs/ARCHITECTURE.md` owns current runtime architecture and current-vs-planned status. Target decomposition is owned by `docs/SYSTEM_BREAKDOWN_STRUCTURE.md`; its operationalization by `docs/architecture/SBS_OPERATIONALIZATION_PLAN.md`; the structural system-of-systems view by `docs/MODULAR_ARCHITECTURE.md`; and the semantic map by `docs/SEMANTIC_SYSTEM_ARCHITECTURE.md`. `docs/architecture/system-context-overlay.md` supplies the context vocabulary, while `docs/plans/V60_ARCHITECTURE_TARGET.md` is historical/plan context rather than current-runtime authority.

Current and target architecture may intentionally differ during transition. Do not read a target boundary as shipped unless `docs/STATUS.md` and runtime evidence support it.

This architecture focuses on the runtime and data model for the Mimer module (the Obsidian vault + ingestion/indexing/agents) within the broader Yggdrasil system.

## Executive Summary

The current architecture is a local-first Mimer runtime, not the full Yggdrasil target system:
- the shipped baseline is vault-first ingestion, registry watcher, DB outbox, worker/indexing,
  PanelAgent, ASK, status/health, and guarded note mutation;
- the current data shape should be read through the three artifact surfaces: human vault notes,
  system companion/continuity artifacts, and rebuildable runtime DB/index projections;
- `ReasoningFacade`, LangGraph, A2A, MCP descriptors, canvas-session scaffolding, and Orchestrator V2 are real repo surfaces,
  but their current status is mixed: some are active runtime paths, some are flagged pilots, and
  some are scaffolding or reference contracts rather than broad production rollout;
- `app/relevance/` ships the Contextual Relevance Engine runtime seam: deterministic vault-native
  moment evaluation, governed materialization into non-authoritative moment artifacts with receipts,
  a read-only Companion "now" / glance projection, and — as of #1964 — the governed proactive
  reach-out loop (`app/relevance/attention_loop.py`, driven by `app/watcher/relevance_tick.py`) that
  records a reach-out or deliberate-suppression receipt per candidate on the relevance tick and
  projects threshold-cleared in-app nudges. OS-push delivery and external connector inputs are not
  yet shipped architecture.
- the planned architecture continues toward capability-based composition, separate Panel and Chat
  interaction surfaces, governed execution, and relation-aware context without treating ASK,
  retrieval, a single agent, or historical AMG/SetDB terminology as the architectural center.

Proposal:
- keep v5.5 as the locked operational baseline,
- treat v5.6 as the closed stabilization and enablement delivery line for safe automation,
  shared reasoning seams, flagged Orchestrator V2 pilot work, A2A/MCP contract hardening,
  and reproducible local verification,
- move unresolved work into explicit post-v5.6 follow-ups instead of reading it as an
  active v5.6 blocker; recent post-v5.6 closures include the A2A lifecycle cleanup (#359),
  the V2 timeout discriminator bug (#456), and v6-driven current-state domain/zone bugs
  (#435/#436/#437),
- keep v6.0 as the target-state architecture lane for interaction/cognition/execution/memory/governance
  separation, capability reuse, Chat canvas planning and bounded scaffolding, Deep Agent introduction, commitments, and richer
  context/relation modeling.

Non-current material is deliberately not restated here: historical system maps, `AMG`/`SetDB`
lineage, legacy snapshot watcher posture, and old module names are background only unless a current
owner document explicitly promotes them.

Related documents and authority boundaries:
- `docs/DESIGN_PRINCIPLES.md` defines the stable design rules for modularity, flexibility, authority separation, and documentation layering. Use it before changing architecture wording or roadmap framing.
- `docs/HUMAN-FLOWS.md` is the user-facing behavior contract. Any architecture change that alters user-visible behavior should be validated against it before shipping.
- `docs/SECURITY_ARCHITECTURE.md` is the security architecture entry point for threat-model tiers,
  review routing, and security invariants. Use it with `docs/SECURITY_TRUST_BOUNDARIES.md`,
  `docs/SECURITY_DATA_FLOWS.md`, and `docs/security/API_SECURITY_MATRIX.md` before changing
  exposure, auth, write authority, provider/tool execution, or boundary-crossing data flows.
- `docs/HEIMDAL/EXTERNAL_SYSTEMS_CONTROL_PLANE.md` owns the target-state operational relationship
  with external helper systems: Heimdal owns their ecosystem catalog, channels, credential
  references, constituent-neutral transport, and lifecycle; Mimer-facing webhook/API/MCP adapters
  remain Integration Fabric-owned. Builder Vault is the intended post-enactment human-readable
  operational record once an authority-capable owner-approved surface is accepted.
- `docs/ENVIRONMENTS.md` defines the active `dev` / `test` / `prod` environment model, including environment invariants, allowed variance, persistence/runtime separation, and production safety expectations.
- `docs/ONTOLOGY_RUNTIME_BRIDGE.md` is the cross-layer reading guide connecting human functions, semantic classes, persistence surfaces, and runtime contracts. It does not replace the owning SoT docs, but it should be used when architecture wording risks collapsing those layers.
- `docs/CONCEPTS/COGNITIVE_ONTOLOGY.md` defines the broader human-first second-brain ontology. This document uses narrower runtime and storage language where needed and should not be read as the full domain ontology.
- `docs/CONCEPTS/ONTOLOGY_VOCABULARY.md` defines the normalized vocabulary and explains where repo terms such as `note`, `object`, `agent`, `source`, and `promotion` drift across layers.
- `docs/CONCEPTS/ARTIFACT_PROJECTION_AND_SOURCE_CONTRACT.md` clarifies how artifacts, projections, and source roles should be distinguished when runtime/store/search layers need narrower representations.
- `docs/plans/ARTIFACT_MODEL_AND_LIFECYCLES.md` defines the forward-line artifact model, three
  surfaces, lifecycle posture, and scenario-bound authority matrix for note identity/healing.
- `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md` defines the companion note as the first-class
  system-surface artifact for continuity and repair.
- `docs/CONCEPTS/INSTANCE_DEVICE_AND_REPLICA_CONTRACT.md` clarifies how instance identity, device roles, replicas, and instance provenance should be understood without collapsing them into artifact identity.
- `docs/CONCEPTS/SALIENCE_AND_ATTENTIONAL_RELEVANCE_CONTRACT.md` clarifies how salience,
  attentional relevance, and surfacing need should be understood upstream of the runtime `zone`
  overlay.
- `docs/contracts/TIMEOUT_AND_SLA_CONTRACT.md` defines the current timeout handling, SLA boundaries, and observable timeout behavior across orchestration surfaces (executor-level per-tool timeout, orchestrator constraints, and A2A limitations).
- Removed historical architecture snapshots are available through git history only and are not authoritative for the current v5.5 baseline.

Function-first reading rule:
- `docs/HUMAN-FLOWS.md` defines what the system is meant to help the human do.
- this document defines how the currently active runtime is wired in order to support some of those
  functions.
- if implementation wording in this document starts to redefine the human purpose of the system, the
  human-flow and concept documents win.

## System Context (Current)

The current runtime sits inside a small local system boundary:
- Human-facing surfaces:
  - the Obsidian vault as the canonical writing and reading surface,
  - the CLI for operator and developer workflows,
  - the HTTP API for ASK, orientation, health, and status.
- Runtime components in this repository:
  - ingestion, watcher, panel, ASK, promotion, worker, and store-facing application code,
  - event emission and observability hooks,
  - settings and contract enforcement.
- Runtime dependencies outside this repository:
  - Postgres/pgvector for canonical store persistence and DB outbox,
  - the local vault filesystem,
  - optional local or remote LLM/embedding providers,
  - optional observability stack components such as Prometheus and Grafana.

In the current v5.5 baseline, the implemented center of gravity is still the Mimer module: vault-first ingestion, indexing, retrieval, and agent behavior around the Obsidian knowledge surface. Other Yggdrasil modules remain useful conceptual boundaries, but they are not equally implemented in the current runtime.

### Deployed infrastructure classification (current reality)

This subsection is **non-SBS-owned**: it is a current-reality infrastructure classification, not a
boundary allocation, and it does not create a new allocation table. The Compose rows describe the
local fallback; `docs/ENVIRONMENTS.md` retains the application placement contract.
[The infrastructure status view](https://github.com/RasmusTho/yggdrasil-infra/blob/main/CURRENT_STATUS.md)
owns dated physical host and service observations. This table is not an inventory of all Mac or
Linux guest services. It applies the four-class
lifecycle-role rule from `docs/architecture/system-context-overlay.md` (SBI-1) — SoI component /
COTS system element (deployed configuration) / enabling system / external system — to every
`docker-compose.yaml` service and every host process listed in
`docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md :: Environment matrix :: Local Compose fallback
matrix (verified 2026-07-06)`. For module/host detail, see `docs/architecture/SBS_BOUNDARY_REGISTER.md` (target SBS
boundary maturity) and `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md` (deploy topology,
ports, gateways) — this table references, and does not duplicate, either.

| Deployed element | Binding | Classification |
| --- | --- | --- |
| `app/`, `mimer_runtime/`, contracts/schemas, companion-note surface | in-repo runtime code | SoI component |
| `db` (Postgres/pgvector, `docker-compose.yaml:2-14`) | compose service | COTS system element |
| `ollama` (`docker-compose.yaml:16-31`) | local fallback compose service | COTS system element |
| Externally hosted Ollama provider, when selected | Environment contract owns endpoint and reachability; this row does not describe the whole model host | External system |
| `api` (`docker-compose.yaml:37-99`) | compose service (SoI component runtime, containerized) | SoI component |
| `worker` (`docker-compose.yaml:101-142`) | compose service (SoI component runtime, containerized) | SoI component |
| `watcher` (`docker-compose.yaml:144-188`) | compose service (SoI component runtime, containerized) | SoI component |
| `companion-ui` (`docker-compose.yaml:190-221`) | compose service (SoI component runtime, containerized) | SoI component |
| Companion UI gateways (dev/test/prod host processes launched by `scripts/lib/companion_ui_startup.sh`, `DEPLOYMENT_AND_ENVIRONMENTS.md` current-reality row "Startup wrappers") | host process, not containerized | SoI component |
| Docker / Colima (container runtime hosting the compose services) | host process | Enabling system |
| Tailscale mesh (`ops/host-setup/README.md`) | host process / network | Enabling system |
| GitHub (CI, registry via GHCR, issue/PR governance — Builder System, `docs/architecture/SBS_OPERATING_MODEL.md:75,84`) | external managed service | Enabling system |
| iCloud (Obsidian vault sync transport, `docs/INTEGRATION_FABRIC_CONTRACT.md:42`) | external managed service | External system |

**Ollama's classification attaches to the deployment binding, not the product name**: the same
Ollama binary is a COTS system element when the runtime provisions and supervises it as the
`ollama` compose service, and an external system when the runtime instead reaches an
already-running Ollama over the network as a host/remote provider — these are two distinct rows
above because they are two distinct bindings, never both at once for a given deployment.

This table classifies lifecycle role only; it does not resolve the dual-role hazard (infrastructure
as both enabling system and a domain of interest the SoI observes/actuates), which is deferred to
the companion thread named in `docs/architecture/system-context-overlay.md`. The Compose entries are
the local fallback classification. Candidate-specific native deployment receipts and remaining
qualification gates belong to [the deployment owner](deployment/DEPLOYMENT_AND_ENVIRONMENTS.md).
Infrastructure observations alone do not establish immutable artifact identity, host isolation,
or cutover acceptance.

The host-global ownership ledger is an additional deployment-boundary guard:
ledger schema v2 stores the selected vault's primary filesystem identity and
canonical parent-chain identities for cross-container verification. A direct
load refuses an established persisted v1 ledger; the fenced registry-consistency
path is the only migration authority. It authenticates the complete mutable
owner record against the registry and owner inventory, verifies the materialized
primary identity and protected root locator, and accepts either the complete
key-authenticated legacy or already-converged ancestor chain or the
key-authenticated portable segment under the `/Users` or `/Volumes` bind mount.
The portable case does not require recreating a prior container's root
namespace, and it does not treat the remaining container-local ancestors as
proof. Migration preserves ownership and transition authority and replaces only
legacy ancestor fingerprints plus the schema marker. Malformed, unknown,
inaccessible, mixed-representation, or unauthenticated state remains
fail-closed and is never reset or rewritten.

## Artifact surfaces (current reading, forward-line aligned)

Read the current architecture through three artifact surfaces:
- human surface: vault notes on the Obsidian writing surface
- system surface: companion notes and related continuity/repair artifacts
- runtime surface: DB objects, chunks, embeddings, summaries, and other local operational views

The owning artifact-model plan is `docs/plans/ARTIFACT_MODEL_AND_LIFECYCLES.md`.
This architecture doc uses that model as the forward-line reading frame and must not reintroduce a
DB-primary or single-rule identity model.

Recovery posture:
- vault note + companion note are the portable file-based continuity set
- runtime DB/index state is rebuildable from that set
- runtime state may help recover a missing companion note, but it is not semantically primary

Same-vault move/rename source support is owned by the dormant HKA placement port. It preserves the
artifact bytes and identity through durable reservation, verified no-clobber activation and explicit
recovery under the full selected MVR/GOV context; locator/Store/index/link repair remains derived.
The [AUTOOPS-05 owner document](YGGDRASIL_AUTONOMOUS_OPERATIONS/DELIVER_IDENTITY_PRESERVING_MOVE_AND_RENAME.md)
owns the supported-filesystem and transition matrix. Authenticated operations installation remains
with #5352.

Dormant classification, human tag edits, and authored collection-order permutations use the HKA
semantic owner with explicit semantic approval, the full selected GOV context, and expected-version
source writes. The [ArtifactContract](contracts/ARTIFACT_CONTRACT.md#dormant-semantic-commands-autoops-06)
owns the exact admitted fields, `member_order` source representation, refusal and receipt/recovery
boundary. Store/index/link projections remain derived; authenticated installation remains #5352.

## Fitness Functions

Fitness functions capture the high-level criteria that must hold true for the runtime to be considered healthy.

In the current baseline, architecture owns the invariants and boundaries, while enforcement is expressed in:
- `docs/TESTING.md` for CI and regression gates
- `docs/STATUS.md` for the current rollout posture and baseline lock
- `docs/OPERATIONS.md` for runtime checks and operator-facing verification

Validation boundary note:
- architecture tests protect current runtime invariants and boundary contracts
- they do not, by themselves, prove that the broader human needs in `docs/HUMAN-FLOWS.md` are satisfied
- when a human-need acceptance scenario reaches beyond the active baseline, keep that distinction explicit in docs and test posture instead of narrowing the scenario to fit the current wiring

At minimum, the following must stay true:
- the DB outbox remains the canonical queue for runtime side effects,
- watcher, worker, and ASK paths remain observable through health/status surfaces,
- note updates remain deterministic and guarded by idempotency/write-safety rules,
- docs and tests continue to enforce the same current-state boundaries.

### Instance model (internal master/satellite plumbing)
- SettingsBundle includes `instance` with `id` (e.g., `home`, `work`, `laptop`), `role` (`master` or `satellite`), and `environment` (`dev` or `prod`).
- Defaults when nothing is configured: `id="home"`, `role="master"`, `environment="prod"`, matching the Reality-MVP single-runtime focus and production-safe baseline.
- Environment selection: resolved from `PKM_ENVIRONMENT` (explicit), `PKM_SETTINGS_PROFILE` mapping (lab→dev, operator→prod), or default (prod). See `docs/ENVIRONMENTS.md`.
- Scope: internal plumbing that informs events/logs, feature gates, and future sync topology; no change to the Obsidian surface or frontmatter.
- Runtime event/status attachment: common outbox event helpers attach `meta.instance_provenance` (`instance_id`, `instance_role`, `environment`) so runtime telemetry can attribute execution context without per-caller wiring.
- Identity boundary: this provenance is operational metadata only and must not alter artifact identity fields (`uuid`, `source_ref`, vault path identity, companion identity).
- Replica posture boundary: recording instance provenance is shipped baseline behavior; replica conflict resolution, transport semantics, and distributed authority remain future work.

## Contracts (concept anchors)

Architecture describes how things are wired today; these documents define what must remain stable as implementations evolve:

- `docs/CORE_RUNTIME_AGENTIC_LAB_BOUNDARY.md`
- `docs/PROJECT_KERNEL.md`
- `docs/CONCEPTS/COGNITIVE_ONTOLOGY.md`
- `docs/CONCEPTS/ONTOLOGY_VOCABULARY.md`
- `docs/CONCEPTS/LAYERING_MODEL.md`
- `docs/CONCEPTS/PORTABILITY_CONTRACT.md`
- `docs/CONCEPTS/ARCHIVE_EXPOSURE_CONTRACT.md`
- `docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md`
- `docs/CONCEPTS/EVENT_COMPATIBILITY_CONTRACT.md`
- `docs/CONCEPTS/CONFIG_AS_PRODUCT_CONTRACT.md`

Connector/Watcher/Inbox decisions (architecture alternatives, watcher matrix, inbox taxonomy, contract tweaks, and guardrails) live in `docs/CONCEPTS/CLOUD_CONNECTORS_DECISION.md`, giving you the detailed connector nomenclature that aligns with the summaries above.

## Component Catalog
- See `docs/COMPONENTS.md` for the canonical, human- and machine-readable list of active components (stores, agents, embeddings, rerankers, eval stack, observability). Update it when wiring new component entrypoints under `app/components/*`.
- The outbox/event system uses a common envelope (`event`, `event_id`, `trace_id`, `source`,
  `timestamp`, `payload`, `meta`, and version metadata for new/changed families) defined in
  `app/events/schema.py` and enforced by architecture tests; emitters should write via outbox
  helpers to preserve the contract.
- The worker owns acknowledgement and dead-letter handling. Composition supplies the index
  and evaluation operations, while a shared failure classifier gives an uncertain send priority
  over transient causes. The existing singleton outbox guard prevents another index effect after
  an uncertain send or lost acknowledgement. Safe pre-dispatch failures remain retryable.
  The guard and cutover rules are specified in `docs/EVENTS.md :: Legacy singleton feature effects`.
- Read-only Browser, promotion-receipt queries and materialized-memory recall traverse complete DB-before-JSONL receipt history incrementally with a read-only server cursor, bounded batches and LF-only JSONL records; consumer predicates precede retention while matching history, duplicate/order and source-failure semantics remain intact. This projection writes no receipt or source and adds no history tail or byte cap; its contract is owned by `docs/VAULT_BROWSER_CAPABILITY_CONTRACT.md` and `docs/CONCEPTS/RECEIPT_TRACE_ACCOUNTABILITY_CONTRACT.md`.

## System-of-systems view

The architecture spine for Yggdrasil as a system-of-systems with a stable kernel and replaceable extension fabric lives in `docs/MODULAR_ARCHITECTURE.md`. That document owns the kernel/extension-fabric framing and the eight-subsystem map (Human Surface, Knowledge & Artifact, Runtime Projection, Capability, Agent/Orchestration, Governance/Authority, Integration Fabric, Observability/Fitness). This document remains authoritative for the current runtime baseline and current-vs-planned status.

For long-horizon decomposition and change-impact reasoning, use `docs/SYSTEM_BREAKDOWN_STRUCTURE.md`. For the transition plan, boundary register, debt register, fitness rules, and critical contract stubs, use `docs/architecture/SBS_OPERATIONALIZATION_PLAN.md`.

The complementary **semantic** decomposition lives in `docs/SEMANTIC_SYSTEM_ARCHITECTURE.md`. That document owns the seven semantic layers (ontology, artifact model, representation, governance/authority, runtime, machine mirror, UI projection), the authority topology over artifacts and runtime structures, and the artifact-flow and runtime-vs-durable boundary maps. Where the structural spine answers "which subsystem runs this?", the semantic map answers "what does this mean, what is authoritative, and how does meaning flow and mutate?".

Lower-level contracts that attach to the spine:
- `docs/INTEGRATION_FABRIC_CONTRACT.md` owns the integration-class taxonomy (human surface, model provider, embedding provider, storage backend, sync transport, parser/OCR, tool/MCP provider, external UI shell, observer/telemetry source, agent runtime), the per-class contract fields, and the authority rule that external components may provide capability, transport, inference, or interface but must not become semantic authority unless promoted through Mimer contracts.
- `docs/CAPABILITY_CONTRACT_MODEL.md` owns the capability definition (distinct from agents, UIs, services, and tools), the standard capability contract shape, and the canonical capability examples (retrieval, orientation, resurfacing, context building, citation checking, memory candidate extraction, note patch proposal, archive exposure, commitment surfacing).
- `docs/EMERGENT_FEATURES_MODEL.md` owns the composition pattern that new emergent features must follow on top of the kernel and extension fabric (`trigger + context bundle + capability composition + policy evaluation + proposal/action + receipt + feedback signal`), and the rule that emergent features must remain observable and must not bypass governance, write guards, provenance, or authority boundaries. Docs-only; does not introduce a runtime composition engine or orchestration framework.

Those contract docs are docs-only architectural framing; current runtime capability, integration, and composition behavior remain owned here and in the narrower adapter contracts.

The current runtime should be read as a small system-of-systems arrangement:
- Obsidian/human editing is the human-surface environment
- system-owned companion artifacts preserve continuity and repair state in the system surface
- local runtime persistence and indexes provide the runtime surface
- watchers, workers, and ingest flows react to changed files and refresh runtime state

This repo's runtime therefore depends on clear boundaries between:
- human meaning-bearing artifacts,
- system continuity artifacts,
- and derived runtime/index artifacts

Those boundaries are narrower than the full Yggdrasil ontology, but they must remain explicit in
current architecture language.

Context Bundles are wired into production runtime read surfaces (2026-06-04, #1559 wave): a read-only
construction route, real retrieval emission through the capability/ports layer, orientation and
resurfacing consumption, governed write-proposal linkage that keeps WriteGuard independent, and a
read-only receipt projection. They are inspectable bridge objects between retrieval, orientation,
resurfacing, and governed write proposals — not canonical truth: they carry no write authority
(`may_write` stays false), promote nothing into memory/knowledge, and bypass no write guard, trust,
or policy gate. See `docs/CONTEXT_BUNDLES_RUNTIME/` and `docs/CONCEPTS/CONTEXT_BUNDLE_CONTRACT.md`.

## Boundary Map (Current)
- Current architecture boundary map (Mermaid source): `docs/diagrams/architecture.mmd`.
- Current rendered/runtime-facing diagram companion: `docs/DIAGRAMS.md`.
- Terminology in the map:
  - `Omgivning (utanför systemgräns)` = actors/services outside this system.
  - `Systemlandskap / driftsberoenden (ej i kodbasen)` = runtime dependencies owned by the system but not part of this repository (for example Postgres, Obsidian, vault filesystem).
  - `Koddomän (denna kodbas)` = components implemented in this repository.
- The map also marks:
  - Internal interface abstractions (`VaultPort`, `KnowledgePort`, store protocols).
  - Representative internal functions used as runtime seams between modules.
- Shared audit emission and its existing cache, optional JSONL and database persistence are owned
  by `app.db.audit`. The execution contract remains public through `app.services.audit`.
  A2A and relation producers use its typed emitter contract. The relation
  index retains ownership of linking, and governance retains authority over admissibility.

## Layered cognitive/runtime architecture

<!-- layered cognitive/runtime architecture -->

The architecture is read across four distinct layers. Collapsing these layers — treating runtime state as canonical cognition, or elevating an execution substrate to semantic authority — is an explicit error. Each layer has a different authority class and a different durability posture.

**Human cognitive surfaces**
- Vault notes in the Obsidian writing surface are the primary durable human cognitive layer.
- Panel (embedded command surface) and Chat (canvas-shaped exploration surface) are human-intent surfaces that interface with the runtime without becoming the canonical cognitive record.
- These surfaces are where meaning lives; runtime infrastructure serves them, not the reverse.

**Governance and semantic authority layer**
- WriteGuard, policy gates, capability contracts, event receipts, and provenance checks form the governance/authority layer.
- This layer defines what transitions are admissible, under what authority, and with what accountability trail.
- Governance authority is not delegated to execution orchestration frameworks; it must remain explicit and observable.

**Runtime orchestration layer**
- LangGraph graph execution, the planner, orchestrator, and bounded agent control flows form the runtime execution layer.
- This layer coordinates deterministic work through explicit state transitions, graph steps, and tool invocations.
- The runtime orchestration layer implements execution contracts; it does not own semantic meaning, canonical cognition, or governance authority.

**Infrastructure and runtime services layer**
- Object store, vector index, DB outbox, companion API, and embedding providers form the infrastructure layer.
- These services are rebuildable operational substrates that support the layers above.
- Database connection inputs are resolved by the configuration and DSN owners. The shared
  binding identifier lives in the domain contract, and database primitives consume it directly.
- Their state is derived and transient relative to the human and system artifact surfaces.

## Layered reading model
- Human cognitive functions are a product-level design lens for why the system exists and what it should help the user do.
- The ontology/policy layer explains what kinds of things the runtime is dealing with and what boundaries or authority bases apply.
- The runtime orchestration layer explains how the current system coordinates bounded work through stores, events, agents, and pipelines.
- The infrastructure layer explains where persistence, transport, provider calls, and process boundaries live.
- Interaction remains architecturally primary on the user-facing side: retrieval, reasoning, ingestion, indexing, and other reusable mechanisms should be read as foundational supporting capabilities rather than as the whole organizing model of the system.
- Not every human function implies a separate runtime agent, service, or queue.
- Deterministic pipelines remain valid runtime substrate when they satisfy the same contracts more clearly and safely than richer agent structures.

## Operational topology (current reality, not locked core architecture)

Current operational reality includes heterogeneous device roles and practical transport choices.
The authoritative user-facing description lives in `docs/HUMAN-FLOWS.md`, while this architecture
document records only the architectural consequence:
- the runtime reacts to changed files rather than treating iCloud or Git as semantically primary
- file-based eventual consistency matters more than any one transport
- device asymmetry is an operational condition, not a different ontology of artifacts
- environment (`dev` vs `prod`) is an operational/runtime distinction, not a different ontology of artifacts or a different semantic model
- one running stack binds one active vault; API/UI and watcher/worker processes must share that binding, and switching the active vault currently requires a process restart — the known containment and follow-up for this live in `docs/architecture/SBS_TRANSITION_DEBT.md` (D13–D14)

See also:
- `docs/HUMAN-FLOWS.md`
- `docs/ENVIRONMENTS.md`
- `docs/CONCEPTS/INSTANCE_DEVICE_AND_REPLICA_CONTRACT.md`
- `docs/architecture/SBS_TRANSITION_DEBT.md` (D13–D14, active-vault topology debt)

## Reading Rules
- This document is architecture-first, not ontology-first: terms such as `object`, `store_objects`, `agent`, and `event` refer to runtime representations and execution units unless stated otherwise.
- `Note` here usually means a human-facing vault note (`Vault Note`) in the writing/human plane.
- `Object` here usually means a runtime/store projection or ingestable unit, not the full meaning of an artifact.
- `Agent` here usually means an architectural/runtime unit; some are rich system agents, while others are closer to deterministic pipelines or execution components.
- `Review`, `promotion`, and related labels should be read as transition/process families in the runtime, not as proof that the ontology has only one lifecycle axis.

## SoT lines
- **SoT v5.5 Reality-MVP baseline (locked)** — watcher auto-run gate + panel action provenance + concurrency/idempotency guardrails on top of the stable vault ingest, hybrid retrieval/ASK, observability/status surfaces, and orchestrator runtime V1.
- **Reality-MVP foundation snapshot** — single-user PKM with stable vault ingest, minimal external ingest, hybrid retrieval + ASK with sources/latency, observability/status surfaces (CLI/API/GUI), and orchestrator runtime V1. Retained as foundation history; superseded by the v5.5 baseline.
- **SoT v5.x Agentic PKM (v5.6 delivered, post-v5.6 follow-up mode)** — Agentic flows extend the v5.5 baseline through PanelAgent, guarded watcher automation, shared reasoning seams, A2A/MCP contract hardening, and a flagged Orchestrator V2 pilot. Satellite Sync (`docs/plans/PROTOCOL_SATELLITE_SYNC.md`) and broader Yggdrasil module expansion remain planned/conceptual, not baseline runtime. Shipped v5.6 pieces include targeted ingest via `ingest-vault-paths`, multi-note panel CLI, registry watcher defaulting, watcher safety gates, planner pipeline + CLI-first orchestration, `ReasoningFacade`, descriptor-based MCP/tool execution, a registry-backed MCP ToolProvider boundary with optional remote descriptor discovery, bounded A2A in-process routing, sync-latency validation, deterministic runtime health checks, V2 checkpoint/resume hardening, V2 retry/backoff observability, and the V2 timeout discriminator fix. Broad A2A delivery semantics, plan-level orchestration timeout budgets, and statistical/infra sync hardening remain post-v5.6 follow-ups.

### Runtime watcher choice
- Registry watcher is the runtime default; start-system flows and Docker compose use `python -m app.cli watcher run` with `configs/watchers.yaml`.
- The registry watcher retains debounce- and rate-deferred changes for ordinary retry under current
  policy; the cursor and recovery boundaries are specified in [Watcher required-delivery cursor semantics](DB_SCHEMA.md#watcher-required-delivery-cursor-semantics).
- The CLI composes the standing-question and debrief interpreters with the watcher. The watcher
  supplies finite file observations; the feature owners determine question eligibility and source
  maps and compute the commitment fingerprint. Observations do not assert new knowledge or change
  the ingest payload contract. A failed question composition leaves the snapshot replayable.
- Settings tiering enforcement: watcher dev/lab tuning env vars are ignored in normal runtime (`PKM_SETTINGS_PROFILE=operator`) and require explicit `PKM_SETTINGS_PROFILE=lab`. See `docs/ENVIRONMENTS.md`; this current settings-profile split is a partial control mechanism, not the full environment contract.
- Legacy snapshot watchers (`vault-watcher-run`, `vault-watcher-daemon`, runtime-loop) are dev-only, require `PKM_SETTINGS_PROFILE=lab`, and are not used in runtime start-system flows or as production surfaces.
- Store object table is canonicalized to `store_objects`; legacy `objects` rows are best-effort backfilled when `store_objects` is empty so runtime reads/writes stay on one table.
- Legacy `scripts/fs_watcher.py` note lifecycle operations route through `VaultPort` (`FilesystemVaultAdapter`) rather than direct sink/pass-through writes. Its optional activation and inventory share the strict producer-policy reader used by guarded legacy recovery; a default vault path is not producer applicability. The configuration, canonical reprojection and refusal contract is owned by [Embedding operational guardrails](EMBEDDINGS.md#operational-guardrails).
- DB outbox is canonical in runtime; JSONL outbox is audit/diagnostic only.

### Environment contract (current architecture reading)
- `dev`, `test`, and `prod` are the active environment model in the SoT. Their purpose, invariants, and allowed variance are defined in `docs/ENVIRONMENTS.md`.
- Environment changes may affect runtime topology, provider choice, diagnostics, fixture data, and tuning, but they MUST NOT change artifact semantics, event contracts, provenance rules, or write-safety boundaries.
- Vault surface, companion/system surface, runtime stores, and operational artifacts must remain separable by environment even when the underlying architecture is otherwise shared.
- Production runtime must prefer conservative behavior, explicit gating, and recoverable failure over convenience.

### Active context and vault bindings

Production request ingress resolves one immutable `ActiveContextSet` before any vault-bound read or
effect. The authenticated request/session carrier outranks the instance default; invalid, stale, or
ambiguous selection fails closed and never falls back to `VAULT_ROOT`, compiled settings, or the
compatibility watcher. The resolved binding IDs, registry generation, and authority snapshot travel
through API, agent, MCP, CLI, retrieval, cache, and projection seams as request provenance.

Nested and provisional bindings, channel-lease transfer, and authority changes are enforced at the
effect boundary as well as at initial resolution. A request cannot cross-read a registered child,
continue from a retired source binding, or widen its binding set after resolution. Retrieval cache
identity includes binding provenance, and request-wide settings must agree across every selected
binding before an effect begins.

The existing picker remains a compatibility bridge: it creates or reuses a scoped selection while
coordinating the single watcher/default rebind transaction. That bridge does not make process-global
state authoritative for a scoped request. Scoped capture now requires an explicit selected target
and exact-context GOV token under the shared binding effect lease. Other vault-bound mutations
presented through a scoped carrier remain sealed with `capability_not_ready`; MVR-06 owns retirement
of the remaining single-watcher and global-resolution adapters.

The protected `settings_rebind.v1` transaction shares its durable receipt contract through
`app.instance.rebind_contract`: instance activation consumes the contract directly, and the registry
watcher remains the receipt producer. This boundary extraction preserves the existing receipt bytes
and lifecycle authority.

During tombstone reactivation, the instance coordinator keeps the binding sealed until the rescan
and durable rebuild receipt complete. The CLI composes the episode and standing-question rebuild
operations from their feature owners. Each replacement is scoped to the binding, and a missing
questions directory is tolerated after invalidation.

### Architecture Statement: Bounded Agents on Shared Foundations
- The architecture is expected to include multiple bounded agents with narrow responsibilities rather than one central general agent.
- Shared scaffolding such as `AgentState`, LangGraph control patterns, common prompts, policies, and capabilities should provide the reusable foundation for those agents.
- Tools/MCP: tools are actions an agent chooses from within its LangGraph or equivalent bounded control flow; they should not be hard-wired at the pipeline/Orchestrator level beyond routing envelopes.
- Foundational capabilities such as ingestion, indexing, retrieval, reasoning support, and execution/governance support remain first-class even when they are not expressed as standalone agents.
- Current adoption is phased and mixed: ASK and PanelAgent are active runtime LangGraph surfaces; Reviewer/pilot and older graph wrappers exist for selected agent lanes, CLI/dev use, or tests; most ingest/index production paths still run as deterministic pipelines until later rollout phases.

### Agent State Spine Contract

<!-- agent-state-spine-contract -->

The shared runtime-state linkage contract is defined in `app/agents/runtime_state.py` and must be satisfied by every agent state class that participates in LangGraph execution.

**Mandatory spine fields (`RUNTIME_STATE_CONTRACT_FIELDS`):**

| Field | Semantics |
| --- | --- |
| `trace_id` | Correlates execution events, health traces, and receipts across components |
| `authority` | Bounded authority class dict; read-only by default; no self-upgrade |
| `authority_basis` | String key naming the authority grant basis (e.g. `"read-only"`, `"explicit-policy"`) |
| `proposal_id` | Links execution state to a write-proposal when applicable; null otherwise |
| `receipt_event_id` | Links execution state to a receipt event when the run produced one |

**Compliance:**

- TypedDict-based state classes inherit `RuntimeStateContract`
- Pydantic-based state classes inherit `RuntimeStateModel`
- All five active state surfaces (`AskAgentState`, `GraphAgentState`, `AgentStateBase`, `PanelAgentState`, `PilotAgentState`) conform to the spine
- The spine is intentionally narrow: it standardizes trace/authority/proposal/receipt linkage; it does not make runtime state a source of semantic truth, does not authorize writes, and does not add durable memory semantics
- WriteGuard remains the mutation gate; the state contract does not override it

Tests: `tests/architecture/test_agent_state_spine.py::test_all_agent_state_classes_carry_trace_id`, `tests/architecture/test_agent_state_spine.py::test_agent_state_spine_compliance`

## LangGraph as runtime execution substrate

<!-- LangGraph runtime substrate -->

LangGraph is the execution orchestration substrate for bounded agent control flows in this runtime. It is not a cognition authority, not a semantic authority, and not the canonical source of truth for human knowledge.

Explicit constraints that must not be weakened:
- LangGraph graph state is deterministic execution state, scoped to a single agent run. It is not canonical cognition.
- LangGraph does not own semantic meaning, vault note content, or domain ontology.
- LangGraph does not govern what is true about the human's knowledge or commitments; those remain in vault artifacts and explicit governance contracts.
- `ReasoningFacade` and LangGraph-backed agents operate as execution substrate over capabilities; they invoke capabilities through explicit planning and do not bypass WriteGuard, policy gates, or provenance requirements.
- A LangGraph graph executing successfully is not equivalent to the human approving, promoting, or canonicalizing any output. Execution output requires explicit governance steps before it becomes a mutation on canonical surfaces.

<!-- runtime state vs canonical cognition -->

**Runtime state is not canonical cognition.** LangGraph graph state, planner state, orchestrator step state, and related runtime execution objects are transient operational records. They describe what an execution did, not what is true about the human's knowledge, commitments, or intent. The vault note (and its companion note) remain the durable canonical surface that outlives any execution run. Runtime stores, indexes, and execution traces are rebuildable projections from the file-based continuity set; they are never semantically primary.

The shared runtime-state linkage contract is intentionally narrow: it standardizes trace identity, authority posture, proposal linkage, and receipt linkage across current agent state surfaces. It does not make runtime state a source of semantic truth, does not authorize writes, and does not add durable memory semantics.

## Agent Implementation Pattern (Current Direction)
- Agents MUST preserve external event contracts and Outbox envelopes during migrations.
- Agents that already use LangGraph should keep explicit state and deterministic tool/event boundaries.
- `ReasoningFacade` now exists as the shared reasoning seam; any expansion of that seam's baseline role or additional shared LangGraph scaffolding must update this document and the owning agent specs in the same change.
- Current agent-specific implementation detail lives in:
  - `docs/AGENTS.md`
  - `docs/PANEL_AGENT.md`
  - active settings and graph specs under `docs/settings/`

Tests: `tests/architecture/test_architecture_tests_validation.py::test_import_boundary_tests_dont_allow_escape_hatches`

## Concurrency & Idempotency
- TypeSafe acceptance consumption locks the owner-only state directory during
  marker creation, validation and fsync. Product and Builder retain separate
  markers; interrupted or invalid publication fails closed before provider contact.
- DedupTaskQueue keeps watcher auto-run tasks keyed by note+hash, feeding the `skipped_dedup` telemetry and preventing duplicate panel executions.
- Event idempotency plus an EventDedupStore in the promotion consumer ensure `promote.intent.created` replays are no-ops; consumers still emit diagnostics when skipping duplicates.
- Optimistic write guard and `DEFAULT_WRITE_GUARD` combined with the per-note opt-out (`ai_panel_auto_run: never` / `ai_panel.auto_run: never`) keep note updates deterministic and fail safe on version mismatches.
- See `docs/CONCURRENCY.md`, `docs/EVENTS.md`, and `app/promotion/consumer.py` for the enacted guardrails and testing strategy.

## Autonomous operation HTTP composition

`app.api.operation_runtime.build_production_operation_runtime` is the named production composition
for the operation kernel. `POST /api/operations` carries bounded intent, stable target identity,
expected version, and explicit selection preconditions. Existing loopback/proxy/API-key admission
and the provisioned principal precede instance reads. WSP resolves every effect with its own GOV
action/write class and write permission; an MVR-05B read carrier supplies no effect decision.
Selection, principal, ownership and binding fences plus GOV token/context validation remain held
through native source and receipt publication. The factory captures the immutable selection record
before context resolution; an effect fences that exact record, refusing any replacement during
composition or before invocation even when the replacement selects the same binding. Native CAS
and namespace reservations remain the last version fences. The host's `operation-receipts.json` reuses `JsonReceiptStore` beside the
instance registry; clients cannot choose its path, token, policy, service reader or receipt.

`artifact.read` returns the HKA byte version accepted by body-edit CAS, from the same native read
as its body. `POST /api/operations/preconditions` observes existing owner versions for a bounded
intent: HKA body version, placement source/destination generations, or raw archive/restore
generation. Capture append has no version requirement. Placement clients provide only a relative
destination intent or filename; the selected native owner resolves and validates it. Observations
hold the original selection and scoped read window, return no token, policy or receipt authority,
and create no kernel reservation or source effect. Execution separately reauthenticates and uses
the supplied frozen versions; a changed source or occupied destination conflicts without silently
refreshing them. An observation is not policy approval or a guarantee that later execution succeeds.

| Family | Production disposition | Canonical owner / remaining prerequisite |
| --- | --- | --- |
| List/read/search/related/discovery | Installed | `read_operation_owners` and the delivered read adapter; degraded reads retain typed owner outcomes. |
| Capture/body edit | Installed for initialized selected bindings | `write_operations` over scoped capture and native HKA CAS; body-edit AuthorityReceipts carry the full selected context. |
| Move/rename | Installed on Linux/macOS | `placement_operations` and `KnowledgePlacementOwner`; the owner qualifies the actual local POSIX filesystem and refuses unsupported namespace semantics before source effects. |
| Archive/restore | Installed only with qualified host dependencies | `archival_operations`; composition supplies the platform archive-volume authority through `app.heimdal.archive_volume`. Existing channel archive metadata, verified volume, fixed reader allowlist, key and the explicit selected member's retention must resolve. Human-knowledge archival remains refused by the owner. |
| Create/proposal apply | Typed unavailable | The delivered EXE creation and Panel producers lack a context-bound scoped production input; their scalar compatibility path cannot borrow the operation token. |
| Classification/tags/order | Typed unavailable | `KnowledgeSemanticOwner` requires an exact human approval owner and its held `semantic_authority_window`; no production approval producer is installed. HTTP intent cannot manufacture it. |
| Finite batch lifecycle | Installed for qualified body edit and local POSIX move/rename | #6456 composes the delivered `BatchOperationCoordinator` through the shared production runtime and existing journal; unavailable semantic/lifecycle families remain excluded. No supervisor is installed. |

Capability discovery uses the same finite installed maps and reports unmet dependencies explicitly.
Kernel uncertainty never clears a reservation or invokes the original effect again. Body edits
may add read-only native receipt evidence while retaining `recovery_required`. After a process
restart the old selection is refused; a newly authenticated selection of the same bindings can
read the historical durable outcome through `GET /api/operations/receipts/{request_id}`.
The chosen target binding is part of host-owned intent before hashing. Native capture retains the
current-selection guard inside its own window and preserves a committed main receipt if a secondary
effect is refused. Native archive publication/raw-generation authority and restore's gated
plaintext/receipt producers carry the same optional final authority callback through their own
waits. Existing independent native producers retain their authority paths and optional-null callback.

`app.api.batch_operation_runtime.build_production_batch_runtime` composes finite authenticated
HTTP preview, inspection, execution/recovery and cancellation over those same canonical owners and
journal. It freezes 1..100 original versioned targets of one qualified kind/context/vault, original
host selection/token bindings, policy ceiling and unchanged deadline in the coordinator's existing
snapshot. Per-item native windows recheck current GOV/selection after waits; the existing run,
snapshot and original-request fences preserve cancellation and concurrent-consumer truth.
A rebuilt runtime can reconcile original native evidence while the original selection is current.
After full WSP reset, properly scoped new read admission can inspect/cancel retained work and read
body receipts, but cannot refresh authority or restart old effects. The exact endpoint contract is
in the [batch owner specification](YGGDRASIL_AUTONOMOUS_OPERATIONS/DELIVER_SAFE_BATCH_EXECUTION_AND_RECOVERY.md#dormant-implementation-and-supported-boundary).

The Companion workspace and broader external MCP v2 consumer are subsequent slices. They must
consume this shared boundary. No MCP v2 tool is installed here; its accepted-ADR/owner-contract
gate remains binding. The five ADR-0061 MCP v1 operations remain unchanged. This source wiring
does not establish deployment, live acceptance, or full cross-surface parity.

## Boundary Enforcement
- Explicit DEV/TEST `text-capture` activation binds the native request to a finite
  API method/path perimeter before route dependencies and handlers. It retains
  foundational identity/write/migration admission while leaving semantic serving
  and producers unavailable; default/full activation retains its existing gates.
  This source support is not full-channel or live acceptance. The deployment
  contract is owned by [Native source preflight and recovery](deployment/DEPLOYMENT_AND_ENVIRONMENTS.md#native-source-preflight-and-recovery).
- Current runtime retrieval uses `ASK_DOMAIN_SCOPE` and `bridge_domains` as compatibility labels
  for a narrower operational-scope filter and explicit inclusion mechanism.
- The active scope is bound PER REQUEST (#2921): the ASK request carries it down to the retrieval
  prefilter, and `ASK_DOMAIN_SCOPE` is the process-level default when a request binds none. See
  `docs/RUNTIME_CORRECTNESS_KERNEL/RUNTIME_SCOPE_PREFILTER_AND_ENVELOPE.md :: Activation in Production`.
- Read these as current implementation terms, not as the full human context model.
- By default, retrieval remains conservative and excludes results outside the active operational
  scope unless explicit inclusion is present.
- The runtime now includes an additive relation-store seam for broader belonging metadata via
  optional `sphere_membership` memberships on artifacts.
- This seam represents broader sphere/context participation only. It does not replace operational
  scope, does not embed permission semantics, and does not make retrieval or ranking relation-driven
  by default in the current baseline.
- Absence of `sphere_membership` data is a normal state and must preserve current runtime behavior.
- Panel/UI sections are a control surface and MUST NOT be indexed as knowledge.
- When writes are blocked (WriteGuard / `safe_mode`), reviewed notes MUST NOT be mutated without explicit intent/APPLY.
- Write enforcement consumes a health snapshot provider through
  `app.write_guard_policy`; `app.write_guard` composes the production health
  evaluator. Injected Vault policies can run without loading health diagnostics.
  The guard owns write admission and only the configured subset of the named
  bootstrap actions bypasses evaluation. See [Health](HEALTH.md) for the contract.

## Reality-MVP Orientation
- Primary focus: make ingestion of the real Obsidian vault stable, add a minimal external ingest path, expose a reliable ASK API, and ship observability plus an interim GUI so the system is usable end to end.
- A derived `zone` overlay is applied on top of the knowledge base; it is computed from signals
  such as usage, recency, and trust rather than from folder names.
- Two planes: Obsidian vault as the human graph (LYT + PARA) with minimal human frontmatter, and an external corpus plane (newsletters/emails/PDFs) that is indexed and retrievable but never rendered as Obsidian notes.
- Metadata backbone lives in the current Store-backed data layer.
  Core-6 frontmatter remains a projection for humans at the vault/runtime boundary (see
  `docs/CORE_CONTRACT.md`), while system metadata (signals, relations, usage counts, agent
  reflections) sits in rebuildable runtime data structures and stores.
- Historical `SetDB/AMG` terminology may still appear in lineage docs, but it should not be read as
  the canonical name of the current baseline architecture.
- Collaboration/multi-user stays out of scope for Reality-MVP; the current work is single-user, vault-first reliability.

## Abstraction boundaries (current direction)

- `KnowledgePort` is the canonical write/read boundary for vault-facing note operations. Healing
  writes and companion-note writes must route through it or approved helpers built on top of it.
- `SyncLayer` is the operational abstraction that reacts to file changes and sync consequences
  without hard-coding one transport as the semantic source of change. In current reality this is
  realized through watcher/worker flows over local files and synced replicas.
- `EmbeddingProvider` is the abstraction boundary for embedding generation. Embeddings are
  provider/model-tagged derived runtime artifacts and must not be treated as stable identity
  records. In current code this is expressed through the embedding config/runtime stack rather than
  a single named interface.

## Zone Overlay
- The runtime currently exposes a derived `zone` overlay for attentional proximity and surface
  shaping.
- Read `zone` as a runtime projection over salience signals, not as the canonical ontology of what
  matters.
- Historical or compatibility language may describe these overlays with temperature-like labels such
  as `hot`, `warm`, or `cold`, but those metaphors are not the authoritative architectural
  semantics.
- Zones are orthogonal to workflow/status handling and to the state axes. They must not be used as
  a proxy for `review_state` or `maturity`, and they remain separate from temporal value
  (ephemeral vs normal vs evergreen longevity).
- A note may be high-value and peripheral, or short-lived and currently active, without forcing one
  axis to stand in for the other.
- Zones are derived from runtime signals such as recency, relations, and usage; they are not
  mandatory folder/tag names and do not dictate file layout.

## Core Contract, State Axes, and Overlays
- Core contract: Core-6 is the minimal semantic projection (uuid, title, origin, source_ref, trust, review_state). Fields may be explicit or derived; see `docs/CORE_CONTRACT.md`.
- State axes: orthogonal and policy-driven via vault settings; policies define which axes are enabled, locked, or forced.
- Current promotion compatibility rule: promotion paths now write `maturity` as the canonical standing
  sink when a standing transition is known (for example `evergreen`), while `review_state` remains
  the canonical review/mutation posture field. Legacy notes or payloads that still express standing
  through `review_state: evergreen` remain accepted as compatibility input, but canonical writes
  normalize that state to `maturity: evergreen` plus `review_state: reviewed`.
- Planner/orchestrator normalization keeps external event compatibility (`promote.intent.created`)
  while routing internal promotion work through explicit transition semantics (`request_promotion_transition`
  with `transition.family = promotion` and `transition.target_maturity`).
- Promotion consumer apply paths now emit `promotion.transition.applied` as a human-legible applied-transition
  receipt linked to the triggering intent/trace, while preserving `promote.done` / `promote.error` as
  execution-result compatibility events.
- Compatibility-only legacy `review_state` inputs still accepted at normalization boundaries are:
  `evergreen`, `processed`, `promoted`, `inbox`, and `logged`. Current runtime callers should not
  produce those values as new canonical state-axis outputs.
- Workflow/status handling such as inbox intake remains distinct from the state axes. Where the
  current runtime still needs inbox-like filtering or routing, treat it as compatibility or
  workflow metadata rather than as the canonical meaning of `review_state`.
- Execution plans are runtime orchestration artifacts. They must not be read as equivalent to the
  human commitment/project layer described in `docs/PROJECT_KERNEL.md` and the commitment concept
  contracts.
<!-- commitment-first-class -->
- Commitment-runtime surface (shipped read-only baseline): runtime includes a bounded commitment read
  model for `next`/`waiting` surfacing, governed transition metadata linking receipts
  (`before_state`, `after_state`, `cause`, `receipt_event_id`, `trace_id`), a receipt-governed
  APPLY gate that rejects state mutations not on the APPLY path (PR #703, issue #694), and
  optional salience/staleness signal consumption in commitment query ranking (PR #705, issue #695).
  Beyond that APPLY gate, commitment mutation, reminders, and automatic closure are not shipped
  (`docs/STATUS.md` owns the delivered read-side scope). Commitments remain distinct from note
  `review_state`/`maturity` semantics.
- Derived / overlay metadata: system-owned overlays such as `zone`, recency, or salience are computed from signals and remain outside the core contract.
- Agent reasoning operates on Core-6 + state axes + policy profiles (see `docs/NOTE_KIND_POLICIES.md`) + derived overlays.

## Note Kind Policies (policy profiles)
- Note kinds are policy profiles, not schemas. `kind` routes policy and does not define structure.
- State axes are orthogonal and selectively enabled by policy per kind.
- Policies can lock axis values and gate agent read/write permissions; defaults live in vault settings (vault-as-GUI).
- Current ingest normalization is conservative: explicit `artifact_kind` values from frontmatter or
  normalized ingest input are accepted only for a small allowlist (`note`, `task`, `knowledge`,
  `reference`, `log`) and then exposed as policy-routing metadata (`artifact_kind` /
  `policy_profile_kind`) while runtime object identity remains `kind="note"`.
- Missing or unsupported explicit kinds degrade to `note` with ingest diagnostics; no path-derived
  kind inference is performed.
- This shipped behavior is intentionally not the full v6 artifact taxonomy.
- See `docs/NOTE_KIND_POLICIES.md` for policy profile examples.

## Planes and Metadata Surfaces
- Vault plane (Obsidian): the human graph of linkable notes; minimal human frontmatter is allowed/encouraged, but the system does not require heavy YAML. Notes belong here when the user might want to read or link them directly.
- External corpus plane: imported newsletters/emails/PDFs/raw docs that should be searchable and
  usable for answers but should not appear as notes. These ingestable artifacts live in the
  Store-backed runtime data layer with origins such as `origin: external_newsletter` and review
  states like `external_raw`.
- Human frontmatter vs system metadata: frontmatter is for user-facing fields (Core-6 plus optional
  policy axes like kind/status/priority); system metadata (signals, zone inference inputs,
  relations, promotions, usage counts) remains in the runtime data layer and stores. Core-6 remains
  a projection ({uuid, title, origin, source_ref, trust, review_state}) and is not the full truth.
- Broader sphere/context belonging can now be stored additively in the relation store as optional
  `sphere_membership` memberships keyed by artifact `uuid`; this is enablement toward richer
  relation-first context handling, not the full v6.0 target state.

### Companion note in the system surface
- For each tracked vault note/uuid the forward-line model defines a companion note under
  `vault/<system_folder>/companions/<uuid>.md`, where `<system_folder>` is the layout-aware system
  folder resolved by `get_vault_system_dir_rel()` (defaults to `⚙️ System`). The legacy
  `_system/companions/` path is a read-only fallback for vaults that have not yet migrated; no
  new files are written there.
- The companion note is a first-class system artifact for continuity and repair, not merely a
  convenience cache or derived runtime projection.
- Companion notes plus vault notes are the portable file-based continuity set and must be sufficient
  to rebuild runtime DB/index state from scratch.
- Runtime DB state may help rebuild a missing companion note during recovery, but that is a
  fallback path rather than proof of DB primacy.
- For the broader mirror/receipt/projection semantics, see `docs/CONCEPTS/MIRROR_RECEIPT_DECISION.md`
  and `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md`.

## Current Runtime Surfaces
1) **Vault ingestion** — CLI/agent path to ingest selected Obsidian folders, normalize vault notes into Core-6 projections, persist them in ObjectStore, emit Outbox events, chunk/index into VectorIndex, and keep provenance intact.
   - Targeted ingest is available via `ingest-vault-paths` for specific markdown files (reuses the same pipeline; first v5.1 watcher-ready step and the entrypoint watchers will call).
   - Panel/runtime entrypoint: `panel run-many` runs the same PanelAgent parse/runtime for multiple notes (emit-only supported) and remains the manual CLI hook for multi-note runs. Watcher auto-run treats AI-fenced notes as candidates once `WATCHER_AUTO_EXEC=1` is armed and only `ai_panel_auto_run: never` (`ai_panel: { auto_run: never }`) blocks the run.
   - Registry watcher: config-driven loop (`configs/watchers.yaml`, `python -m app.cli watcher run`) emits `panel.scan.requested` and `ingest.vault.changed`, appends `watcher.run` audit events for status counting, writes heartbeat + tick logs, and enqueues DB outbox events. JSONL outbox is audit-only.
   - Legacy snapshot watcher (`vault-watcher-run`) is dev-only and not used in runtime start-system flows.
2) **External corpus ingest (minimal)** — a small drop folder/pipeline for real external documents ingested as `external_raw` runtime objects, stored in ObjectStore and indexed without surfacing as vault notes (txt/md drop-folder CLI implemented; newsletters/PDFs can extend the same path).
3) **ASK API** — FastAPI endpoint returning answer text plus sources `{uuid, title, origin (vault/external), zone overlay if known, path/source_ref}` and latency; uses hybrid retrieval over both planes with an in-process HybridStore that is a cache-through of the durable `store_vector_index`, rebuilt via `rebuild_from_durable_index()` on first use per process (KERNEL-05, #2767 — audit invariant I-D3; full capability-promotion writeback tracked as a follow-up issue). `zone` is passed through when present on the hit payload, but derived zone coverage is not guaranteed baseline behavior.
4) **Orientation API (read-only seam)** — FastAPI endpoint returning a situational frame without requiring a query term. It composes only derived runtime signals (recent activity, open-loop proxies, and context-change hints) and exposes explicit explanation fields (`leave_point`, `open_items`, `notable_change`) with no mutation intents.
5) **Observability backend** — status service that aggregates per-store projection counts (vault vs external), ingest timestamps/errors, and ASK query counts/latency; exposed via CLI and interim GUI.
6) **Interim GUI** — simple FastAPI-served page (root `/`) that shows status (object counts, last ingest, ASK stats) and an ASK input with answers + visible sources; explicitly a temporary observability/interaction surface.
7) **Panel action catalog & watcher settings** — the canonical action catalog (`docs/settings/panel-actions.md`) + `vault/@Settings/watchers.md` describe allowed `watcher_allowed` actions, auto-run env (`WATCHER_AUTO_EXEC`), and outbox paths; `python -m app.cli settings-explain` and `python -m app.cli settings-validate` emit provenance + validation output for reviews.
- Runtime-gating settings deltas from `settings/local.md` now route through the same governed seam and emit `SettingsWriteReceipt`s for watcher-detected file edits to `enableVaultWatcher` / `enableAutoIndexing` (#2512).
- The first-vault authenticated bootstrap/initialize prerequisite (#5366) is delivered as an additive backend seam: it creates the first registry/default binding and returns a server-owned scoped selection, but does not activate the shipped client or claim full request-hot-path delivery; #3860 retains that integration authority.
8) **Active-context selection and scoped reads (WSP seam, MVR-03/05B #3857/#3860)** — `POST/PUT/GET/DELETE /api/companion/active-context/selection` drive a TTL-bound, process-local `ContextSelectionStore` keyed by an expiring server-minted bearer used *in addition to* the #2223 gate. Scoped search, ASK, and vault-note routes resolve exactly one immutable, generation-stamped `ActiveContextSetV1` from `X-Active-Context-Session` or the higher-precedence `X-Active-Context-Override`; an explicit missing or stale carrier fails closed and cannot downgrade to a legacy read. Each scoped filesystem read revalidates registry binding revision/root and holds the existing shared binding-effect lease through I/O. Retrieval/cache provenance carries context generation and the non-reversible selection digest. Selection carries no operation authority: action, write class, and permission stay separate GOV inputs per call. The immutable context and principal types have one passive definition in `app/domain/active_context_v1.py`; the public Vault module exports those same class identities. WSP resolves selection and GOV independently authorizes each binding. Governed writes require a revisioned principal and hold the existing principal fence through the effect; historical revisionless reads remain supported. Legacy scalar routes and the v0 `ActiveContextResolver` remain named compatibility adapters; scoped capture uses the context-bound governed-write protocol described below.
9) **Governed capture and live-meeting client seam (CDLM)** — the Hub admits audio/image/video/document originals only on durable raw-write + event-commit receipts; persists meeting session/segment gaps; exposes revisable transcript/default-analysis projections; guards editor-owned `user_note` bytes from every derived writer; and finalizes transcript, analysis, and verbatim notes as three separate create-once artifacts. Bifrost retains originals and unacknowledged notes locally, renders the five durable transfer states, and keeps “your notes” separate from “AI keeps updating.” Hub remains the only entity-merge executor/journal authority. The shipped `main` capability is test-channel-proven by run `cdlm10-868e042e59`; this architecture claim does not imply prod activation or physical-device HCAP-09 acceptance.
10) **Eval failure capture and draft review** — schema-violation dead letters and `UNKNOWN` classifications create companion-note-class drafts under the layout-aware vault system folder. A human promote/reject decision persists provenance through the guarded, observed-version write path; promotion changes the draft's review status only. The read-only reconciliation report resolves exact, kind-matched references to existing golden cases or schema-test fixtures. Golden-set or fixture integration remains a separate reviewed code change; the report and decision path do not write those targets. See `docs/eval.md :: Eval stack overview` and `docs/RUNTIME_CORRECTNESS_KERNEL/FAILURE_TO_EVAL_CAPTURE_LOOP.md :: Reviewer surfacing`.
The MVR-05B compatibility mutation bridge is separately identified: legacy vault mutations carrying either scoped bearer fail `capability_not_ready`, while callable `/capture/compatibility` and `/note/save/compatibility` routes require an authenticated opaque binding/revision precondition and never downgrade to the legacy route. The shipped scoped picker sends capture to `/capture/scoped` with its bearer and rendered target binding; note edits and carrier-free capture retain the compatibility journey.
The bridge's current effect boundary also holds the shared `compatibility_ingress_window` from
final principal/binding/revision validation through the filesystem and authority-receipt effects;
the corresponding rebind transition takes the exclusive side of that window. Independently
mounted provisional-memory, Companion, Canvas, and Panel mutation routes fail closed on retained
`X-Active-Context-Session` or `X-Active-Context-Override` carriers before their vault effects.
Capture now adds the MVR-05C explicit-target DecisionToken, final principal/GOV revalidation and
shared ownership/binding lease through append, optional same-note proposal and durable receipt. The
remaining named mutation adapters retain their bounded compatibility bridge. The shipped write and
transfer contract is owned by `docs/contracts/GOVERNED_WRITE_PROTOCOL.md`.

All current runtime surfaces build on the same Store abstraction (ObjectStore, VectorIndex, RelationIndex), event envelope, and vault-first write boundary.
The pure `DomainObject` data contract lives in `app.domain.object`; `app.objects`
retains its public import and owns the persistence facade. The in-process plan store
indexes only plan, source and event identifiers, independently of the planner model.
Domain plan conversion preserves provenance without invoking the store or emitting events.

## Current vs Planned Status

| Area | Actual status | Planned / non-baseline status |
| --- | --- | --- |
| Mimer runtime | Active baseline: vault ingest, registry watcher, DB outbox, worker/indexing, PanelAgent, ASK, status/health, and guarded writes. | Broader Yggdrasil module expansion remains conceptual/planned unless a current owner doc says otherwise. |
| Cross-device capture + live meeting | Shipped on `main`: receipt-gated Bifrost custody and five-state queue; governed Hub media/meeting routes; revisable transcript/default analysis; fail-closed user-note ownership; separated final artifacts; test-channel composed receipt on #4383. | Prod-channel activation is release work, not implied. Physical-device locked-screen/call/Watch-haptic truth remains the operator receipt on bifrost#21. Rich templates, participant inference, public ingress, and client-side merge execution remain out of scope. |
| Artifact persistence | Active reading model: human vault notes, system companion notes, and rebuildable runtime DB/index projections. | v6 target-state work refines writing/retention/system surfaces; it must not revive DB-primary or AMG-primary wording. |
| Watcher path | Registry watcher (`python -m app.cli watcher run`) is the production-facing default; legacy snapshot watchers and `runtime-loop` are lab/dev-only. | Sync and autonomy validation continue through bounded harnesses and follow-up slices. |
| PanelAgent | Active governed mutation-capable surface with action catalog, watcher gates, provenance, and write guards. | Richer cognition may support Panel later, but execution remains downstream of policy, validation, and events. |
| ASK | Active v5.x API/runtime surface over hybrid retrieval and answer composition. | Deprecated as the v6 architectural center; retrieval becomes a reusable capability. |
| Reasoning/LangGraph | `ReasoningFacade` exists; ASK and PanelAgent use LangGraph in active runtime paths; reviewer and note-hygiene reasoning now route through the shared facade seam while preserving existing write-authority boundaries. Provider/model selection stays behind the shared registry/resolver seam: TCD chooses the lowest declared intelligence that adequately handles the task and spends deeper capability only when expected avoided cost justifies it, for both internal Yggdrasil reasoning and external harness invocations. | Broader Promotion/Hygiene graph adoption remains phased and gated; facade adoption does not imply full LangGraph baseline rollout or production Deep Agent expansion. |
| Model Access | A provider-neutral `ModelAccessRouter` facade and strict route/receipt provenance contract sit above the LLM resolver. Product and Builder retain separate policy, registry, and credential authorities. The repository includes configurable VLAN-first executor paths with typed Tailscale fallback, no-inference catalog and route-preflight checks, and provider-neutral Product capability health. Non-mock Product chat/completion and embedding inference now route through the Mac Product API; clone-local profiles select registry-backed targets, while the caller preserves and validates embedding identity and dimensions. Product callers do not select host transport or credentials. This is repository support verified with an in-process ASGI boundary and mocked provider I/O; it does not establish live Mac host configuration, a satellite route, or deployment activation. A received non-200 status is preserved if its error body cannot be read or exceeds the configured bound; only a fully decoded explicit path-local code can select another network path. | Parent #5819 still requires live route acceptance; host configuration, actual provider access, satellite selection, and release-channel activation remain separate gates. Model Inquiry retains its single-target, no-fallback policy. See `docs/LLM_ROUTING.md` and ADR-0066. |
| Orchestrator | V1 is default. V2 is flag-selected via `ORCHESTRATOR_VERSION=v2` and includes dependency-aware parallel scheduling, event/trace compatibility, compensation/rollback, retry metadata handling, retry/backoff observability, checkpoint/resume with configurable interval persistence, and the #456 timeout-discriminator fix for documented executor `tool_timeout` errors. With a checkpoint store, V2 verifies a pre-effect checkpoint for admitted bound Builder mutations and requires reconciliation of uncompleted mutations on resume. Per-tool timeout via `tool_timeout_seconds` setting is supported on both V1 and V2 (see `docs/contracts/TIMEOUT_AND_SLA_CONTRACT.md`). | Broad V2 adoption is not baseline. Plan-level timeout budgets and repo-wide A2A/runtime delivery SLA remain non-baseline. |
| A2A | Internal schema and audit helpers are current-state contracts (`agent.request.created`, `agent.response.created`, `agent.error.created`); routed in-process agent calls exist where handlers are registered. | No production A2A transport, retry queue, dead-letter queue, or repo-wide delivery SLA is claimed. |
| MCP/tools | Descriptor registry, registry-backed internal ToolProvider boundary, validation, deterministic/mock execution, internal tools, and gated real `mcp.vault.append_note` exist. The Builder CLI supplies an explicit BuilderOps tool binding, which requires enablement and an exact allowlist entry. Product-only orchestration can run without the BuilderOps implementation. `MCPToolProvider` retains local descriptor discovery and optional remote descriptor merging, while direct provider execution fails closed with `admission_required`; the provider is dormant pending admission-derived execution wiring. The distinct producer-side `mimer-mcp` sidecar is shipped under ADR-0061 A2/B1/C1: it delegates only ask/governed-capture/retrieve-search/note-read/health to the governed HTTP API, uses stdio, and opens no listener or new auth surface. Its demonstrated support evidence is the hermetic JSON-RPC stdio client journey recorded on parent #3366; that evidence is not a claim of general third-party-client or production-runtime support. | Streamable HTTP, per-device auth, generic vault writes, receipt read-back, and support for any client not individually evidenced remain deferred, separately gated follow-ons. |
| Orientation / Resurfacing / Salience | Minimal read-only runtime seams delivered: orientation frame (`app/orientation/runtime.py`, returns `leave_point`/`open_items`/`notable_change` without a query), resurfacing candidates (`app/resurfacing/runtime.py`, emits "why now" signal provenance without mutation), and opt-in derived salience/staleness signal payload on retrieval (`include_signal_payload=True`). Contracts accepted per FINDING_AND_REORIENTING spec (#392); no durable salience field is stored on any artifact. | Full interaction-surface integration (Panel/Chat consumption), relation-aware signal fusion, and resurfacing-triggered mutations remain future work outside these capability seams. |
| Decision-history admission | A read-only Pre-mortem admission adapter (`app/calibration/premortem_admission.py`) accepts exactly one explicit canonical `decision_record`, reuses `resolve_vault_uuid` plus CAL-01 `iter_outcome_receipts`, excludes governance/cross-scope/unresolvable material before rendering, and emits only citation-resolved evidence with content-free coverage counts. | Reflective/model packets, recommendations, outcome inference, scheduling, profiles, writeback, and a user-facing Pre-mortem surface remain unshipped. |
| Temporal posture | Removed on 2026-12-19 by #6859. The read-only experiment delivered by #3549 (`app/temporal/posture.py` with the `config/temporal_posture.v1.json` allowlist) never gained a production caller, so its code, config and tests were deleted. No temporal review overlay ships. | Any temporal review overlay, revalidation or validity claim needs a new issue. |
| Context dimensions | Canonical payload contract delivered in `app/context_dimensions.py` (`ContextDimensions`: `scope: str` defaulting to `"default"`, `sphere_memberships: list[str]` defaulting to empty, `situated_identity: str \| None`), replacing the legacy single-`domain` field (`from_legacy_domain` maps old `domain` values into `scope` for back-compat). Threaded through runtime paths: the vault watcher extracts per-note dimensions from frontmatter (`app/watcher/vault_watcher.py::extract_context_dimensions_for_note`, `scope`/`domain` frontmatter keys with global-scope fallback); the orientation seam passes the dimensions through unchanged (`app/orientation/runtime.py::pass_through_context_dimensions`); the observability status service surfaces the most recent dimensions from the index outbox as `ContextDimensionsStatus` on the status payload (`app/observability/status_service.py`, `app/observability/status_model.py`). Orchestrator plan-context resolution (`app/orchestrator/runtime.py`, `app/orchestrator/v2_runtime.py`) and the event envelope/outbox schema (`app/events/models.py`, `app/events/schema.py`, `app/services/outbox.py`) also carry `context_dimensions` as a `scope`/`sphere_memberships`/`situated_identity` payload. Delivered per `docs/SCOPE_SPHERE_SITUATED_IDENTITY/` (#645, implementation #730/#731/#733, cross-surface tests #759). | Panel/Chat consumption of the payload, relation-aware use of `sphere_memberships` in retrieval/ranking, and richer `situated_identity` semantics beyond pass-through storage remain future work outside this capability seam. |
| Chat / Deep Agents | A read-only Chat cognition scaffold exists for planning/decomposition through the shared `ReasoningFacade`. Separately, canvas co-authoring (Phases 1–4, closed 2026-06-09 per `docs/CANVAS_CHAT_SURFACE/README.md`) is shipped flag-gated behind `CANVAS_ENABLED` (off by default) for direct in-place note-body edits plus governance routing (CLI/API session flow, served Companion UI region, `/coauthor` body edits, and Chat-to-Panel handoff for governance-bearing intents). Canvas intent classification uses bounded typed Product MARR judgments, with the service unavailable until its own approved development acceptance. Uncertain results take the read-only UNKNOWN path; confirmation and write authority remain with the existing guards. See `docs/LLM_ROUTING.md`. | Chat is the planned canvas-shaped interaction surface; the current canvas slice is non-baseline, non-prod by default, and does not by itself establish the full future Chat surface. Any broader Chat or Deep Agent mutation remains gated through governed execution. |
| Satellite sync | Instance/device plumbing and sync-latency validation harnesses exist. | Full satellite-sync behavior remains planned, not a current runtime claim. |

## Operational and Implementation Detail

The following topics are part of the current system, but their detailed behavior is owned by narrower documents:
- persistence backends, startup paths, and runtime topology:
  - `docs/OPERATIONS.md`
  - `docs/INFRASTRUCTURE.md`
- retrieval, reranking, and ASK behavior:
  - `docs/COMPONENTS.md`
  - `docs/LLM.md`
  - `docs/RETRIEVAL.md`
- note-update, panel, and promotion specifics:
  - `docs/PANEL_AGENT.md`
  - `docs/HUMAN-FLOWS.md`
- observability, health, and CI/runtime verification:
  - `docs/OBSERVABILITY.md`
  - `docs/HEALTH.md`
  - `docs/TESTING.md`

## Post-v5.6 Follow-ups (Non-baseline)

These topics are real parts of the repo and roadmap, but they are not baseline-defining architecture for the locked v5.5 runtime:
- broader Reasoning/LangGraph rollout beyond the currently active and pilot agent paths
- full A2A runtime semantics beyond the current internal schema, audit helpers, and in-process routed calls
- broader remote MCP ToolProvider/runtime integration beyond the current descriptor registry and optional remote descriptor-discovery seam
- Orchestrator V2 broad adoption, and any future plan-level timeout budget or repo-wide A2A/runtime delivery SLA beyond the delivered #446 per-tool timeout/SLA contract
- future satellite-sync behavior

Treat these as post-v5.6 follow-up or specialized-reference topics owned by:
- `docs/ROADMAP.md`
- `docs/plans/V56_FORWARD_LINE.md`
- `docs/plans/PROTOCOL_SATELLITE_SYNC.md`
- `docs/AGENTS.md`
- `docs/tracks/*`

## Layered System Architecture (v6 Direction)

<!-- layered-cognitive-runtime-architecture -->

The v6 direction is non-baseline and does not override the locked v5.5 baseline or delivered v5.6 contracts. Its layers, capability boundaries, and future runtime posture are owned by the target-state documents named above, `docs/CAPABILITY_CONTRACT_MODEL.md`, `docs/INTERACTION_SURFACES_AND_AUTHORITY/`, and `docs/ROADMAP.md`. Current runtime claims remain in this document and `docs/STATUS.md`.

## Interaction Surfaces

Current interaction-surface implementation status is stated in the System Context and `docs/STATUS.md`. Authority and future Panel/Chat crossings are owned by `docs/INTERACTION_SURFACES_AND_AUTHORITY/`; Vault Browser action modes and scope by `docs/VAULT_BROWSER_CAPABILITY_CONTRACT.md`; and Companion entry/shell composition by `companion-ui/docs/SYSTEM_ENTRY_POINT_SPEC.md`. These pointers do not promote future interaction work to the baseline.

## Capability Model

Current capability wiring and its runtime status are stated in the System Context. Reusable capability and target-state composition are owned by `docs/CAPABILITY_CONTRACT_MODEL.md`, the relevant capability contracts, and the target-state owner documents; they do not turn a planned interaction model into shipped runtime.

## Historical Material

Historical topology, older runtime surfaces, and superseded architecture detail are no longer retained as live repo files. Use git history only when that background is needed. For current-state questions, the active sections above are authoritative.

## GitHub Delivery Control Plane (development governance)

GitHub delivery governance is a Builder System concern, not runtime architecture. `GitHub Issues / PRs / CI` remain durable delivery truth; `Dispatcher SQLite` is the volatile coordination primitive; the external BuilderOps Vault provides advisory material; and Project is an optional projection. `AGENTS.md` and `docs/development/` own the task-contract, claim, PR, CI, and verification workflow; their rules must not be inferred from this document.

Native PR intake can explicitly retain an open governing Issue for post-merge proof; its input and
receipt contract lives in `docs/development/PR_HOT_PATH.md :: PR Body Preparation`. This intake is
separate from dispatched/fenced merge authority, whose closure resolvers still require closing Issues.
Section reviewed 2026-10-24 against the native constructor/publication and production CI regressions
in `tests/scripts/test_publication.py` and `tests/governance/test_issue_pr_governance.py`.

## BuilderOps Build Plane

<!-- builderops-build-plane -->

BuilderOps is the Builder System operating plane, not product/runtime authority. Its authority boundary is owned by `docs/adr/ADR-0010-builderops-vault-authority-boundary.md`; BuilderOps mechanics by `docs/builderops/`. Repository owner documents remain authoritative for runtime truth.

## Release Channel Identity

<!-- release-channel-identity -->

Release-channel identity is implemented by `app/config/channel.py`; its current capability contract and channel model are owned by [`docs/RELEASE_CHANNELS/README.md`](RELEASE_CHANNELS/README.md), with [`docs/RELEASE_CHANNELS/DEFINE_CHANNEL_IDENTITY.md`](RELEASE_CHANNELS/DEFINE_CHANNEL_IDENTITY.md) as its subordinate target-state task specification. Deployment and environment posture, qualification, and current placement are owned by `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md` and `docs/ENVIRONMENTS.md`; this section makes no additional live-placement claim.

## Companion UI design handoff reference

Companion UI is a client/projection of the runtime; it does not replace the vault as the durable human authority. Its entry/shell contract is `companion-ui/docs/SYSTEM_ENTRY_POINT_SPEC.md`, its interaction authority is in `docs/INTERACTION_SURFACES_AND_AUTHORITY/`, and its Vault Browser scope is in `docs/VAULT_BROWSER_CAPABILITY_CONTRACT.md`. Dated design handoffs are supporting material, not architecture authority.
