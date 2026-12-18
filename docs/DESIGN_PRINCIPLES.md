State: SoT v5.5 baseline locked with the forward line clarifying v6 design direction.
Doc role: Core SoT
Authority: Canonical design principles for how architecture and roadmap changes should be framed. This document owns the stable principles for modularity, flexibility, authority boundaries, and documentation layering. It does not override current runtime behavior defined in `docs/ARCHITECTURE.md` and `docs/STATUS.md`.
Owner: Architecture / SoT coordination
Last reviewed: 2026-09-14

# Design Principles

## Purpose

This document defines the stable design principles that guide architectural evolution in the Agentic PKM / Mimer system.

It exists to keep high-level design work systematic:
- principles define the enduring rules,
- architecture defines the system structure,
- roadmap defines transition sequencing,
- status defines current truth,
- track and spec docs define implementation detail.

## Scope

- System-level design principles for modularity and flexibility.
- Authority boundaries for interaction, cognition, execution, memory, and governance.
- Shared visual-language rules for new and revised human-facing components.
- Documentation-layer rules for where architectural intent, sequencing, and implementation detail belong.

## Out of Scope

- Current runtime wiring and implementation detail.
- Sprint planning, backlog management, or task decomposition.
- Narrow subsystem behavior owned by documents such as `docs/PANEL_AGENT.md`, `docs/EVENTS.md`, or `docs/COMPONENTS.md`.

## Related Docs

- `docs/ARCHITECTURE.md` — active system structure and runtime boundaries.
- `docs/ROADMAP.md` — migration sequencing and adoption gates.
- `docs/STATUS.md` — present-tense operational posture.
- `docs/AGENTS.md` — current runtime agent architecture.
- `docs/CAPABILITY_CONTRACT_MODEL.md` — capability contracts and authority classes.
- `docs/LLM_ROUTING.md` — deterministic model/provider route selection and identity guards.
- `docs/plans/V60_ARCHITECTURE_TARGET.md` — wanted-state context for larger target-state moves.
- `companion-ui/docs/DESIGN_HANDOFF_GOVERNANCE.md` — governed external-design handoff for
  Companion UI.

## Reading Order

- Read this document before making structural changes to architecture or roadmap language.
- Read `docs/ARCHITECTURE.md` next for current-state and near-term structural boundaries.
- Read `docs/ROADMAP.md` for sequencing.
- Read `docs/STATUS.md` to confirm what is active now.
- Use plans and track docs only after the owner docs are clear.

## System Design Principles

### 1. Boundary-First Design

**Routing metadata:** ID `DP-01`; applicability `architecture-boundary-change`; owner `docs/DESIGN_PRINCIPLES.md :: 1. Boundary-First Design`; required reading `docs/ARCHITECTURE.md :: Boundary Enforcement`; enforcement `manual-review`.

- Define stable system boundaries before defining implementations.
- Separate responsibilities before choosing tools, runtimes, or event families.
- A design is incomplete if authority, mutation rights, or accountability boundaries are unclear.

### 2. Capability-Based Composition

**Routing metadata:** ID `DP-02`; applicability `capability-or-orchestration-change`; owner `docs/DESIGN_PRINCIPLES.md :: 2. Capability-Based Composition`; required reading `docs/CAPABILITY_CONTRACT_MODEL.md :: Capability definition`; enforcement `manual-review`.

- Reusable capabilities are preferred over monolithic central-agent decomposition.
- Capabilities should be composable, testable, and reusable across multiple interaction surfaces.
- Agents and orchestrators may use capabilities, but capabilities should not become hidden control centers.
- Bounded template-based agents remain valid when narrow responsibilities, shared scaffolding, and predictable behavior are important.

### 2A. Interaction-First Architecture

**Routing metadata:** ID `DP-02A`; applicability `human-interaction-surface-change`; owner `docs/DESIGN_PRINCIPLES.md :: 2A. Interaction-First Architecture`; required reading `docs/INTERACTION_SURFACES_AND_AUTHORITY/README.md :: Human needs this serves`; enforcement `manual-review`.

- Interaction is primary for the user-facing architecture; retrieval, reasoning, transformation, ingestion, and indexing are foundational supporting capabilities.
- The architecture should be organized first around how the human interacts with the system, what authority that interaction carries, and which foundational capabilities support it.
- Retrieval should not become the conceptual center of the architecture just because it is widely reused.
- Different interaction surfaces may share capabilities while still preserving different authority, persistence, and output semantics.

### 2B. Foundation Before Agency

**Routing metadata:** ID `DP-02B`; applicability `cognitive-foundation-change`; owner `docs/DESIGN_PRINCIPLES.md :: 2B. Foundation Before Agency`; required reading `docs/ARCHITECTURE.md :: Layered cognitive/runtime architecture`; enforcement `manual-review`.

- Ingestion, indexing, retrieval, and memory maintenance are foundational cognitive-system capabilities, not secondary plumbing.
- Advanced agency is a core requirement of the system, but the foundation should be strong before the most ambitious agent behavior is rolled out broadly.
- Foundation work should therefore be treated as enabling core capability, not as a detour away from the agentic goal.

### 2C. AI and Agentic Substitution With Contract Preservation

**Routing metadata:** ID `DP-02C`; applicability `cognition-or-implementation-substitution`; owner `docs/DESIGN_PRINCIPLES.md :: 2C. AI and Agentic Substitution With Contract Preservation`; required reading `docs/CAPABILITY_CONTRACT_MODEL.md :: Standard capability contract shape`; enforcement `manual-review`.

- AI models and agents may replace a deterministic implementation when they improve the usable human outcome; determinism is not an acceptance criterion by itself.
- The substitution is valid only when the owning contract remains explicit and verifiable: inputs and outputs, authority class, provenance, verification/evaluation, failure or withdrawal behavior, idempotency/recovery, and the applicable human or agent acceptance boundary.
- AI and agentic execution may own explanation, synthesis, planning, and bounded workflow execution when the owning surface admits those responsibilities. Model reasoning and proposals must remain distinguishable from source-owned facts.
- AI must not replace source-owned authority, authorization or admission, effect identity, receipts/readback, safety invariants, or recovery decisions. Cognition may propose or select an allowed path; it does not create permission or evidence by itself.
- Where exact reproducibility is part of the contract, use a deterministic implementation or deterministic test double/fallback. Otherwise model unavailability must remain an explicit degraded or withdrawn state rather than silently becoming a fabricated deterministic result.
- This principle permits AI-assisted Builder/DevUI overview, explanation, synthesis, and bounded agent workflows while preserving the authority and evidence boundaries defined by `docs/ARCHITECTURE.md`, `docs/CAPABILITY_CONTRACT_MODEL.md`, and the relevant owner contract.

### 3. Separation of System Layers

**Routing metadata:** ID `DP-03`; applicability `layer-or-import-boundary-change`; owner `docs/DESIGN_PRINCIPLES.md :: 3. Separation of System Layers`; required reading `docs/adr/ADR-0071-package-registry-and-layer-ratchet.md :: Decision`; enforcement `blocking`.

- Interaction, cognition, execution, memory, and governance are distinct layers.
- A layer should have one primary responsibility and a clear contract with adjacent layers.
- A layer may depend on another layer’s contract, but should not absorb its authority.
- Changed (2026-12-18, #6846): the code-level projection of these layers onto `app.*` packages — interaction import-protected, forward-only direction and leaf-like foundation, with known violations in a shrinking baseline — is governed by `docs/adr/ADR-0071-package-registry-and-layer-ratchet.md` (superseding the withdrawn ADR-0013). `docs/architecture/package_registry.json` assigns each package its layer and generates the contracts in `importlinter.ini`.

### 4. Explicit Mutation Authority

**Routing metadata:** ID `DP-04`; applicability `durable-or-external-mutation-change`; owner `docs/DESIGN_PRINCIPLES.md :: 4. Explicit Mutation Authority`; required reading `docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md :: Rules for writes (automatic vs confirmed vs never)`; enforcement `manual-review`.

- Mutation rights must be explicit and narrow.
- Cognition alone must not imply execution authority.
- Any path that can mutate durable state must be policy-bounded, auditable, and reviewable.
- The architecture may include multiple governed mutation paths; the design goal is governed mutation, not necessarily one exclusive mutation surface.

### 5. Governance Before Autonomy

**Routing metadata:** ID `DP-05`; applicability `cognition-automation-or-governance-change`; owner `docs/DESIGN_PRINCIPLES.md :: 5. Governance Before Autonomy`; required reading `docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md :: Human-first posture: inference-first, friction-on-crossing`; enforcement `manual-review`.

- Governance is a prerequisite, not an afterthought.
- New cognition or automation must be introduced only where policy, admissibility, provenance, approval, and auditability remain intact.
- Read-only cognition surfaces should precede mutation-capable autonomous behavior.
- The system is expected to span a spectrum from manual to automated and from reactive to proactive; governance must hold across that full range.

### 6. Contracts Over Implementations

**Routing metadata:** ID `DP-06`; applicability `public-contract-or-interface-change`; owner `docs/DESIGN_PRINCIPLES.md :: 6. Contracts Over Implementations`; required reading `docs/CAPABILITY_CONTRACT_MODEL.md :: Standard capability contract shape`; enforcement `manual-review`.

- Stable contracts matter more than specific implementation choices.
- Event names, runtimes, and libraries may evolve; authority boundaries and contract semantics should remain clear.
- High-level docs should define invariants and interfaces before concrete mechanisms.

### 7. Modularity With Replaceability

**Routing metadata:** ID `DP-07`; applicability `runtime-or-component-substitution`; owner `docs/DESIGN_PRINCIPLES.md :: 7. Modularity With Replaceability`; required reading `docs/MODULAR_ARCHITECTURE.md :: Kernel and extension fabric`; enforcement `manual-review`.

- The system should be designed so individual mechanisms can change without collapsing the whole architecture.
- Frameworks such as LangGraph, Deep Agents, or future execution runtimes are replaceable implementation choices, not architectural identities.
- Roadmap language should avoid binding the architecture too tightly to one tool before the contract is stable.

### 8. Flexibility Without Semantic Drift

**Routing metadata:** ID `DP-08`; applicability `semantic-model-or-generalization-change`; owner `docs/DESIGN_PRINCIPLES.md :: 8. Flexibility Without Semantic Drift`; required reading `docs/CONCEPTS/ONTOLOGY_VOCABULARY.md :: Source of truth rule`; enforcement `manual-review`.

- Flexibility does not mean vague authority.
- Generality should come from clean seams and reusable contracts, not from collapsing distinct concepts into one runtime construct.
- When a distinction matters semantically, the design should preserve it even if one implementation temporarily compresses it.

### 9. Volatility Isolation

**Routing metadata:** ID `DP-09`; applicability `cross-layer-coupling-or-volatility-change`; owner `docs/DESIGN_PRINCIPLES.md :: 9. Volatility Isolation`; required reading `docs/adr/ADR-0042-design-principles-9-volatility-isolation.md :: Decision`; enforcement `advisory`.

- Mimer should be treated as a modular, differentiated decomposition, not as one undifferentiated agent runtime.
- Interaction, cognition, execution, memory, and governance must be able to evolve at different speeds.
- Cross-layer coupling should be deliberate, minimal, and documented.

### 10. Single-Operator Scale

**Routing metadata:** ID `DP-10`; applicability `scale-complexity-or-infrastructure-change`; owner `docs/DESIGN_PRINCIPLES.md :: 10. Single-Operator Scale`; required reading `docs/PROJECT_KERNEL.md :: 3. System Principles (must always hold)`; enforcement `manual-review`.

- The system serves exactly one human on trusted personal infrastructure. Design for that
  reality, not for a hypothetical enterprise deployment.
- The simplest mechanism that satisfies the current contract wins. Enterprise-grade patterns —
  high availability, horizontal scaling, multi-tenancy, zero-trust internal auth, pluggable
  provider abstractions for hypothetical futures — require an explicit contract or ADR demand;
  they are never default posture.
- Ready beats perfect: ship the boring version and let real usage generate the evidence for the
  next iteration. Robustness investment follows observed failure, not imagined failure.
- Data integrity and the governed-mutation invariants (Principles 4–5) are not relaxed by this
  principle; they are what single-operator trust rests on.
- The builder-side twin of this principle is `AGENTS.md :: Proportional delivery` (right-size
  default); this principle governs product architecture, that one governs how we build.

### 11. Shared Visual Language

**Routing metadata:** ID `DP-11`; applicability `human-facing-visual-change`; owner `docs/DESIGN_PRINCIPLES.md :: 11. Shared Visual Language`; required reading `companion-ui/docs/DESIGN_HANDOFF_GOVERNANCE.md :: Yggdrasil design-system gate`; enforcement `blocking`.

- Every new or revised human-facing visual component, whether it belongs to a Product surface or a
  Builder surface, must use the canonical **Yggdrasil Design System**.
- The token source is `design-system/yggdrasil/` (DTCG JSON plus the deterministic `build.py`),
  versioned by `design-system/yggdrasil/VERSION`. Its generated
  `companion-ui/companion-app/colors_and_type.css` is the repository's binding token sheet for
  governed design handoffs; never edit a generated sheet by hand. The matching live design system
  must pass the `.codex/skills/yggdrasil-design-handoff/SKILL.md` parity gate before external design
  generation.
- Two themes: **Yggdrasil Dark** (the default) and **Yggdrasil Light "Shell"** (a per-user choice,
  graduated 2026-09-25). Density is `comfortable` or `compact`. Components never branch on theme or
  density; both are token and material swaps.
- Effects rule: glow and grid are opt-in `.fx-*` state markers, never resting decoration. Shell's
  night-city motion (`.fx-city`) stops under `prefers-reduced-motion`. Readable text never uses
  `--fg-3`.
- The owner doc is `docs/YGGDRASIL_DESIGN_SYSTEM_V2/README.md`.
- Existing Yggdrasil primitives should be reused before a new primitive, token, or visual idiom is
  proposed. A necessary extension is an explicit design-system proposal, not a silent local
  invention.
- This principle governs visual language only. A component's behavior, authority, persistence, and
  shipped-state truth remain with its local owner contracts.
- This is a rule for new and revised work; it does not claim that every historical surface already
  conforms.

## Documentation Design Principles

### Document Responsibilities

- `docs/DESIGN_PRINCIPLES.md` owns stable design rules and document-layer boundaries.
- `docs/HUMAN-FLOWS.md` and `docs/AGENT-FLOWS.md` own flow-level function contracts: what the
  system is for from the human's perspective, and how helping agents use the system to serve
  those flows. Human Flow is upstream of Agent Flow.
- `docs/CONCEPTS/*` own concept definitions; flow contracts bind to that vocabulary and must not
  redefine it.
- `docs/ARCHITECTURE.md` owns structural boundaries, responsibilities, and invariants.
- `docs/ROADMAP.md` owns sequencing, gates, and intentional deferrals.
- `docs/STATUS.md` owns current operational truth.
- `docs/plans/*` and `docs/tracks/*` own implementation planning and detailed delivery work.

### Documentation Rules

- High-level docs should describe invariants, boundaries, and decisions, not backlog tasks.
- Backlog-like decomposition belongs in tracks, specs, or implementation plans.
- If roadmap text starts to read like a kanban board, move detail into a track or plan doc.
- If architecture text starts to prescribe implementation mechanics prematurely, move detail into a reference or plan doc.
- If status text mixes present truth with aspirational direction, split the aspirational part into roadmap or plan docs.

### Anti-sprawl Rules

Prefer consolidation over document creation. Before adding a doc: update the owning doc, move
duplicated material into one canonical location, replace repeated explanations with pointers, add
`Changed:` notes where an owner contract is amended, and demote or delete stale plan/research
text when safe. Keep bridge docs short and directional, runtime truth in
Architecture/Status/Operations, concepts in concept contracts, and flow-level function in
Human Flow / Agent Flow.

A new document is acceptable only when all of the following hold:
- no existing owner doc can own the material cleanly;
- placing the material in an existing doc would create a mixed-authority document;
- the new doc carries a clear `Doc role`, `Authority`, `Owner`, `Temporal class`,
  `Review cadence`, and `Source of truth` header and is registered in `docs/DOCS_INDEX.md`;
- the new doc reduces overall confusion rather than increasing it.

## Change Classification Rules

- Current-state correction:
  - Fixes a mismatch between current implementation and accepted SoT.
- Enablement change:
  - Creates modular seams or governance scaffolding without claiming the target state already exists.
- Target-state change:
  - Introduces a larger structural shift that depends on broader design alignment and phased adoption.

When in doubt, classify the change before editing the docs.

## Sequencing Rules

- Treat stabilization lines such as v5.6 primarily as invariant layers, not as sacred linear delivery order.
- Respect the contracts those lines establish even when target-state design work begins in parallel.
- Extract the must-have blockers from a stabilization line before moving structural work forward; do not assume every active item is a prerequisite.
- Starting target-state design early is valid when it does not break current contracts or blur current truth.

## Decision Heuristics

- Prefer adding a capability when a function should be reused across multiple agents or surfaces.
- Prefer adding or refining a layer when authority or responsibility is unclear.
- Prefer a plan or track doc when the content is mainly sequencing, work breakdown, or implementation detail.
- Prefer a current-state SoT doc change only when the system truth has already changed or is changing in the same bounded work.
