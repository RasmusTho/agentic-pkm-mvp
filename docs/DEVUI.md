State: Accepted strategic target-state owner-function contract (2026-08-07). `devUI` is the working
owner-facing name. Separate CKM/BuilderOps surfaces and the connected read-only Overview/Focus
repository shell are delivered; the complete owner experience, authenticated approval path,
live delivery controls and owner receipt/trial loop remain targets.
Doc role: Builder System owner-function and experience contract
Authority: Owns the accepted owner-experience goal and guardrails for what the Product Owner must be
able to see, decide, initiate, follow, and verify through devUI. Existing CKM, delivery,
authentication, execution, and GitHub mechanism contracts remain binding.
Owner: Builder System governance
Temporal class: Strategic target state with an explicit current-state section
Review cadence: Event-driven
Source of truth: This document owns the owner experience. Accepted ADRs and linked capability
specifications own the mechanisms; live GitHub, CI, dispatcher, and receipt evidence owns delivery
truth.
Last reviewed: 2026-09-19 for #5595 trust-frame compact disclosure, #5594 owner-language/progressive-disclosure delivery, #5596 evidence-axis
presentation, #5520 source wiring, #5522 managed read-journey writeback, and #5527 bounded Issue
source-text projection.
Prior broader current-state and milestone review: 2026-09-12 at `main`
`c7a4da3a80a1108b269bd8e88c4535a17499290a`, #5399 delivery ledger and #5181's cited operational receipts.
Earlier Stage A verification baseline: `origin/main` `34c5c933e8bd72da117a0f6e0e1b9a05d1123bd3`, live GitHub state
for #4741, #4742–#4749, #4768, #4833, #4834, #4835, #4836, #4838, #4841, and #4857, the merged
withdrawal receipt in PR #4751, the admitted local Focus route in PR #4771, the admitted
direct-loopback Overview route in PR #4772, the ARO-03 contract and route-test-selection recovery
in PR #4789, the `Via`-transit admission repair in PR #4792, the merged #4835 prerequisite in PR
#4901, the merged connected shell in PR #5157, the owner-doc promotion in PR #5200, and the final-
main #4748 proof receipt; ADR-0057,
ADR-0062, ADR-0064, ADR-0065, the CKM and BuilderOps Cockpit owner contracts, the Deterministic
Delivery Orchestration specification, the merged Builder System process clarification in PR #4692,
the advisory Builder System devUI execution audit in PR #4689, and the merged Focus and Conversation
Port specification in PR #4699.

# devUI — the owner flow for Yggdrasil development

> Audience: the Product Owner directing Yggdrasil development. This document describes what the
> owner should be able to do. Queues, workers, leases, worktrees, and provider adapters are
> implementation detail, not the owner workflow.

`devUI` is a working name until a suitable Yggdrasil name is chosen. It describes an experience,
not a package, command, or route. The existing `make dev-ui` starts Companion UI and must not change
meaning because of this document.

## Core idea

devUI is where the Product Owner makes development and build decisions from one coherent picture.
The owner should not have to reconstruct the situation from documents, Issues, PRs, CI, agent
threads, and receipts.

devUI is the sole normal owner-facing umbrella for Builder System interaction. BuilderOps Cockpit,
CKM views, and Signboard are internal capability providers and transitional or diagnostic surfaces,
not products the owner must choose between. Their names, routes, stores, and source topologies must
not define primary navigation or split one owner journey across subsystem UIs.

Its primary success criterion is reduced cognitive load: the owner can keep directing the project
without first rebuilding an internal model of the delivery machinery.

## Dev System runtime boundary

The complete Builder System / Dev System has one intended cohesive runtime home: TARS VM `bob-1`
(VM ID `102`, formerly `vm102`), running guest/system `builder-system`. Dev UI is one read-only
projection component of that system, not the system's
whole deployment and not Product Runtime. BuilderOps and its internal providers supply the
source-owned operational read paths; GitHub, Git, review, CI, merge, closure, promotion, and
Product/Runtime-owned evidence remain external authority boundaries. TARS/Proxmox remains the
external host qualification and VM control boundary. The model-service dependency is external
unless a later receipt explicitly proves another placement.

This is target placement, not current residency. Dev UI must not show a component as deployed,
healthy, or ready from a VM screen, Project view, default-engine container, or unbound guest check.
The complete component inventory and gaps are owned by
[`docs/BUILDEROPS_CONTROL_PLANE/README.md :: Complete Dev System VM-102 topology contract`](BUILDEROPS_CONTROL_PLANE/README.md).
The read-time view may surface the inventory and its freshness/refusal state, but it cannot create
local workflow state, duplicate lifecycle authority, or upgrade a missing receipt into proof.

The ordered schemas are owned only by the
[VM-102 evidence and receipt contract](BUILDEROPS_CONTROL_PLANE/README.md#vm-102-evidence-and-receipt-contract).
Dev UI consumes those source receipts without copying their schema. If any source or component is
unavailable, Dev UI withdraws only the affected claim and leaves the gap visible; it never infers a
deployment, rollback target, or owner acceptance.

The owner-authorized [bounded manual DevUI component promotion](BUILDEROPS_CONTROL_PLANE/INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#bounded-manual-devui-component-promotion)
from #6105 may install and technically verify only this read-only projection before full-system
qualification. Its component record supplies no full-system/source qualification, pilot, trial or
owner acceptance. The full-system receipt chain and remaining acceptance gates stay independent.

### Discovery/control-plane boundary

devUI is a discovery and control plane, not a separate documentation portal. It may index, project,
label, explain, and navigate to authoritative repo, GitHub, BuilderOps, source, and PKM surfaces;
it must not become the canonical copy of normative documentation, Builder Vault working material,
task truth, or promotion decisions. The cross-plane authority and artifact-lifecycle vocabulary is
defined in [`docs/architecture/INFORMATION_AUTHORITY_MODEL.md`](architecture/INFORMATION_AUTHORITY_MODEL.md),
[`docs/architecture/ARTIFACT_CLASSIFICATION_AND_LIFECYCLE.md`](architecture/ARTIFACT_CLASSIFICATION_AND_LIFECYCLE.md),
and [`docs/architecture/DEVUI_DISCOVERY_ARCHITECTURE.md`](architecture/DEVUI_DISCOVERY_ARCHITECTURE.md).

The owner loop has four verbs:

```text
see → decide → act → verify
```

The internal systems may implement a longer chain:

```text
intent → capability → evidence and gaps → delivery request → preview
→ approval → delivery run → receipt → CKM reassessment
```

This is one experience, not merged authority. CKM only describes. The authenticated delivery
boundary approves exact scope. GitHub, CI, review, merge, and closure prove what happened.

### Intent and evidence continuity

Discovery and delivery are short, nested loops inside the owner flow, not sequential phases. New
evidence or a late change may return an item to its owning intent, assumption, decision,
specification, or acceptance criterion. The change remains legal when the owning source records what
was superseded and why, the consequence for active work is visible, and affected verification is
rerun. Routine reversible implementation choices remain in Issue, Git and PR evidence.

devUI should make the source-owned path from intent or need through normative decision, capability
or specification, Issue, PR/SHA proof, and optional owner validation progressively visible. It must
show an absent, stale, unlinked, unassessed, or unavailable edge honestly and must not create a
persistent intent store, infer correlation, or convert the Delivery Graph Projection into authority.
Verified delivery, **Ready to try**, tried by owner, and owner accepted are separate facts. See
`docs/audits/BUILDER_SYSTEM_INTENT_EVIDENCE_GOVERNANCE_2026-08-10.md`.

## Cognitive-load contract

The devUI home has three stable zones:

1. **Now** — what is moving, what is safely continuing, and what is blocked by the system.
2. **Needs you** — only decisions that genuinely require Product Owner authority.
3. **Ready to try** — delivered results whose evidence is complete enough for owner evaluation.

Every surfaced item answers, without opening another product:

- what it is and why it is shown;
- its single owner-facing state;
- what happens next;
- whether the owner can or must act;
- source freshness and any material uncertainty; and
- the result or receipt when one exists.

The default view hides Issues, PRs, SHAs, workers, leases, worktrees, provider sessions, and raw
source graphs. They remain available as progressive technical detail and source links. The owner
must not understand CKM, DDO, BuilderOps, dispatcher, GitHub, or CI as separate products to use the
core flow.

devUI may render a **Delivery Graph Projection**: a read-time, rebuildable composition of existing
authorities linked by typed references and receipts. It does not persist a Delivery Knowledge Graph,
copy source lifecycle state, or become a new authority store. A new dashboard module, top-level
mode, status, or durable entity is out of scope unless it removes an owner reconstruction step that
the three zones cannot answer.

### Delivery Graph Projection boundary

The versioned devUI composition envelope declares when the view was composed and, for every provider
claim it uses, the source identity, source-specific snapshot or reference, watermark or
`captured_at`, completeness, and any typed refusal or withdrawal reason. It is rebuilt from CKM,
BuilderOps/DDO, GitHub, Git/worktree, CI, review, merge, dispatcher, and receipt evidence at read
time. A missing, stale, refused, or unlinked input remains visible as that source's condition; the
envelope must never replace it with an inferred link, zero, empty result, or durable cache.

The following existing authorities remain the minimal model. devUI links them; it does not normalize
them into a universal object hierarchy or a shared lifecycle state machine.

| Concern | Existing authority or contract |
| --- | --- |
| Meaning and scope | Owner docs, ADRs, task specifications, GitHub Issues, and `IssueScope` |
| Delivery proposal and approval | `DeliveryRequest`, `DeliveryPreview`, `ApprovalEvidence`, and `DeliveryInitiation.v2` |
| Execution | DDO plan/reducer, attempts, typed reducer effects, worker context/invocation/result contracts, BuilderOps journal/outbox |
| Result facts | GitHub/Git/CI/review/merge readback and typed receipts |
| Capability learning | CKM-derived/provenance-bound evidence and BuilderOps retrospective records |
| Owner view | This read-only, rebuildable composition envelope |

### Shared read-envelope validation

Before a provider adapter supplies an owner-facing claim to a devUI composition, it must prove a
shared read-envelope at its public boundary. The contract is provider-local and projection-only:
it validates what that provider can support for this read, without normalizing or taking ownership
of the provider's source facts.

- **Semantic shape.** The envelope identifies the provider and source, declares the claim or
  withdrawal it can support, and distinguishes fresh evidence, measured empty, missing, stale,
  unavailable, refused, and degraded states. A refusal or degradation is typed with a reason and
  affected claim; it is never converted to a healthy value, inferred link, zero, or empty result.
- **Serialization shape.** The public serialized envelope preserves the semantic state, source
  identity, source-specific snapshot/reference or watermark, `captured_at` freshness, completeness,
  and typed refusal/degraded detail needed by a consumer to render the claim honestly. Internal
  objects may have richer fields, but serialization must neither drop a material state nor invent a
  value absent from the source.
- **Authority preservation.** Provider identity, source references, and freshness/completeness
  metadata remain attributable to the provider's existing authority. Composition may join them at
  read time, but cannot upgrade provenance into authority or collapse independent source states
  into a devUI lifecycle.

Typed/dataclass/dictionary shape alone is insufficient evidence unless the public serialized
envelope and semantic states are covered by provider-boundary tests or equivalent fixtures. Those
checks must exercise both supported and refused/degraded material so composition can rely on the
rendered contract rather than an adapter's internal representation.

Provider envelope validation cannot create task, issue, lifecycle, priority, or source authority.
It creates no persistent devUI store, registry, cache, or control path; GitHub, CI, receipts,
Cockpit, CKM, Signboard, BuilderOps, and each provider's own source remain authoritative for their
respective facts.

Do not add general-purpose `OwnerIntent`, `CapabilityDeliveryIntent`, `DeliveryScope`,
`DeliveryApproval`, `ExternalEffect`, `EvidenceSnapshot`, `AgentSession`, or `WorkspaceLease`
objects for this experience. The listed contracts, source-specific snapshots, carrier envelopes, and
separate lease models already carry the necessary semantics. A future persistent owner-intent or
needs register requires a separate authority, privacy, and demonstrated-use decision; **Needs you**
is a projection zone, not such a register.

Delivery facts stay multidimensional rather than advancing through one devUI state. Required checks
green, merge, Issue closure, promotion or availability, **Ready to try**, owner tried, and owner
accepted are separately evidenced facts with separate owners. No earlier fact implies a later one;
in particular merge is not delivery, delivery is not promotion, and **Ready to try** is neither an
owner trial nor acceptance. Owner-tried and owner-accepted remain future typed receipts until their
governing authority exists.

Claude and Codex handoffs use the existing durable chain
`WorkerContextPack → WorkerInvocation → provider/session carrier → WorkerResultV2`
`(with StructuredWorkerResult) → Receipt`. Provider/session identifiers and model metadata are
provenance only. Resumption reads the BuilderOps journal, typed receipts, and live provider readback;
it never treats chat history as delivery authority.

### Decision-support and information-depth contract

Low cognitive load does not mean low information. devUI reduces the mental work of locating,
joining, and interpreting evidence; it does not remove evidence needed for a sound decision. The
surface therefore organizes each item around three situation-awareness questions:

1. **What is happening?** — the current owner-facing state and source freshness.
2. **What does it mean?** — why the item is shown, material uncertainty, and consequence for the
   goal or capability.
3. **What happens next?** — the next legal transition, who owns it, and the consequence of waiting.

Information is disclosed in a fixed depth rather than split across products:

1. **Glance** — state, why now, next step, and whether owner action is legal.
2. **Understand** — capability context, dependencies, uncertainty, expected result, and material
   limitations.
3. **Verify** — evidence groups, freshness, receipts, and source-level provenance.
4. **Inspect** — Issues, PRs, SHAs, workers, leases, raw graphs, logs, and exact technical fields.

Moving deeper must not replace, summarize away, or reclassify the underlying evidence. It reveals
the same selected item's evidence with more precision. This is progressive disclosure without
information loss.

The following decision-science rules are binding presentation constraints:

- **Needs you is a high-precision signal.** False owner escalations create alert fatigue and train
  the owner to ignore the surface. An item enters this zone only with a named owner authority
  category; missing or ambiguous technical evidence remains a system block in **Now**.
- **Decision support is organized around the owner's goal, not subsystem topology.** CKM,
  BuilderOps, DDO, agents, and GitHub appear as evidence sources, never as the primary navigation.
- **The selected context stays spatially and semantically stable.** Cockpit, detail, command, run,
  and receipt preserve the same subject, goal, scope, and evidence frame so the owner does not have
  to remember or mentally rejoin them.
- **Quantified claims retain their denominator and limitations.** Prefer concrete forms such as
  “3 of 8 required checks remain” over an unexplained score or percentage. Aggregate maturity,
  confidence, risk, or priority numbers never replace their components.
- **Automation confidence is item-specific and evidenced.** Show freshness, completeness,
  disagreement, and limitations for the actual recommendation; do not use one global “AI
  confidence” indicator as a substitute for evidence.
- **A genuine owner decision is presented as one decision.** Show the recommendation, viable
  alternatives, consequence of each, consequence of waiting, and the exact evidence and scope the
  action will bind. Routine agent choices and technical recovery are not offered as owner options.

## Scope

### In scope

devUI is the Product Owner's entry point to:

- see capabilities and their evidence;
- see work in progress, delivered, flawed, and forgotten;
- understand freshness, uncertainty, missing sources, and conflicting claims;
- choose a capability, problem, or bounded Issue set;
- review a proposal with scope, exclusions, risk, cost, and acceptance meaning;
- approve the exact preview through an authenticated boundary;
- see the active run, its next legal step, and meaningful stops;
- pause, resume, cancel, or supersede a run when delivery policy permits it; and
- receive a terminal receipt and see how it changes capability evidence.

### Out of scope

devUI is not:

- Product Runtime or a normal end-user Yggdrasil surface;
- a new source of truth for capabilities, Issues, PRs, CI, or delivery;
- a task, queue, lease, worker, merge, or closure system;
- permission for CKM scores, findings, or model proposals to select work automatically;
- a replacement for GitHub, repository contracts, branch protection, CI, or verification;
- a place that automatically turns technical uncertainty into an owner decision;
- a browser-local store for durable decisions; or
- required for the underlying CLI/API delivery path to work.

### Conditional future scope

Durable owner dispositions such as `done`, `ignore`, and `never_show_again` may later appear in the
same experience, but only after ADR-0065's cutover, privacy, retention, API, and UI decisions. They
are not delivery-run states and are not part of the first devUI acceptance.

## Owner functions

### Orient the whole system

The home view uses the three stable zones from the cognitive-load contract. Technical attention that
an agent or deterministic rule can handle remains in **Now**; it must not inflate **Needs you**. The
first view uses owner language and freshness. A dead or unread source must never look like zero.

### Orient the Product/Runtime SoI evidence

Overview may include the target **SoI Evidence View v0** lens defined in
`docs/DEVUI_SOI_EVIDENCE_VIEW/README.md`. It lets the owner inspect a named Product/Runtime SoI
scope through a source-owned evidence vector from intent through owner outcome. It is complete only
relative to an owner-declared denominator and does not claim whole-Yggdrasil ecosystem coverage.

This is neither a Focus subject nor Builder System Control. Product/Runtime SoI and Builder System
Control are separate roots that share source-state presentation semantics but not identity,
denominator, authority, maturity semantics, or command scope. Unknown, missing, stale,
unavailable, refused, and measured-empty material remains explicit. The lens must never create a
new graph, task, lifecycle, registry, score, writer, or owner-acceptance inference.

### Understand a capability

For each capability, devUI shows what the system should do, what is confirmed or only candidate,
the relevant specs/code/tests/receipts, evidence gaps, current work, and what “delivered” means in
that context.

CKM maturity may help orientation only with its components, citations, limitations, and freshness.
An aggregate never sets scope by itself; sources must remain reviewable and pass the applicable
measurement-quality gate.

### Review work without becoming the agents' project manager

Work appears as a comprehensible chain from intent to terminal receipt. The owner sees the current
state, why it is waiting, and the next legal transition. Internal identifiers appear only on demand.
Normal use never requires a query string, file path, Issue identifier, or other free technical key.

### Use a contextual command surface

Commands are attached to the selected capability, problem, delivery proposal, or active run. devUI
does not require a global command language or a second task system. A short owner-authored outcome
may seed a proposal, but it cannot bypass evidence selection, exact preview, authentication, or
delivery policy.

The command surface shows one primary next action, or explains why no owner action is legal. Work
that AI can safely continue is not turned into an owner button. Authority-bearing commands use
outcome language, remain visibly separate from links and read-only analysis, and return a receipt.

### Review and approve an exact proposal

A proposal answers: goal, affected capability or bounded work, evidence, included and excluded
scope, dependencies, risk/cost/uncertainty, delivery meaning, and consequences of waiting.

This belongs to the planned DDO-06 `DeliveryRequest.v1` and `DeliveryPreview.v1` path. These are
specified target contracts, not delivered building blocks. devUI must not introduce a parallel
intention type.

Approval binds the exact request, preview, current source freshness, and acceptance profile. If any
of these change, a new preview and approval are required. A devUI button is never authority itself:
it calls the separately authenticated control boundary and receives a traceable receipt.

### Follow by exception and receive results

Normal work proceeds without owner monitoring. devUI returns attention only for a true owner
decision, an unexpected terminal stop, a consumed policy/budget, or a receipt ready to read or try.

A terminal receipt shows outcome, changed version, evidence, passed/missing verification, delivery
meaning, remaining risks, and CKM reassessment. “Merged” and “ready for you to try” are not always
the same. A durable “tried by you” receipt remains a separate future decision (INV-DG-7).

## Owner language and source states

| Owner language | Meaning |
| --- | --- |
| **AI can continue** | An explicit rule and all deterministic gates allow the next bounded step. |
| **Your decision is needed** | A named canonical Human Exception category reserves the decision for the owner. |
| **Blocked by evidence or system** | Required evidence, a dependency, conflicting/ambiguous technical authority, or safe recovery is missing. |

Exhausted retries or a difficult technical error are not, by themselves, owner decisions. DDO-04
currently routes `authority_conflict` and Issue-contract drift to `owner_decision`; DDO-06 must bind
each case to a canonical Human Exception or reclassify it before devUI can render owner language.

| Source state | Owner presentation | Decision consequence |
| --- | --- | --- |
| Fresh and evidenced | Claim, source, timestamp, limitation | Can support a proposal if other gates pass |
| Stale or last-good | Dated prior CKM snapshot with warning | Orientation only; cannot carry freshness-dependent preview/approval |
| Unavailable, unread, unsupported, refused | Source could not support its claim | Dependent claim is withdrawn; never rendered as zero/empty |
| Missing, unassessed, absent, unlinked | Known gap or missing relation | Visible gap; a required gap blocks but is not automatically an owner decision |
| Fresh empty or measured-zero | Dated positive result from a readable source | Can render empty/zero only with its watermark |
| Degraded model access | Reason and affected analysis | No hidden model/provider fallback or fabricated analysis |

The facade is not one atomic cross-system snapshot. Each source retains its own snapshot identity,
`captured_at`, and watermarks. Excessive skew, freshness mismatch, or authority mismatch blocks
preview/approval. Last-good applies only to a source that owns a dated snapshot, primarily CKM;
devUI must not create a durable cache over BuilderOps Cockpit live reads.

## One owner experience, internal capability providers

| Owner experience | Internal responsibility |
| --- | --- |
| The complete owner-facing shell, navigation, context, and language | devUI |
| Capabilities, evidence, gaps, candidates, freshness | CKM; always derived and non-authoritative |
| Work in motion, delivered, flawed, forgotten | BuilderOps Cockpit read-time join and its sources; internal provider, not owner destination |
| Queue, claim, lease, and activity evidence | Dispatcher and Signboard data contracts; Signboard UI remains operational/diagnostic, not owner navigation |
| Proposal and exact preview | DDO request and plan compiler |
| Approval, initiation request, typed lifecycle-command admission | Separately authenticated action boundary within devUI |
| Legal transitions and next effect | DDO reducer |
| Journal, fencing, idempotency, reconciliation, run view, outbox/effect adapters, receipts | BuilderOps control plane |
| Issue, PR, SHA, CI, review, merge, closure truth | GitHub, Git/worktree, dispatcher, verification chain |
| Model/provider/reasoning and honest degradation | Model Access Substrate, ADR-0064 |
| Future owner dispositions | ADR-0065 API and receipt boundary after its gates |

The CKM view and authenticated action region may share a shell without sharing authority. If the
action API is unavailable, reading stays available and clearly read-only. If CKM is stale or down,
active delivery does not change lifecycle. A UI failure must never create, repeat, or assume an
external effect.

This separation is an implementation and authority concern, not an owner mental model. devUI
composes the providers into one subject-centred experience and translates their technical states
into the shared owner language above. Provider identity remains reachable under **Inspect** for
provenance, repair, and diagnostics, but normal use never requires opening a CKM, Cockpit, or
Signboard product. A provider failure degrades only the claims it owns and remains visible in the
same devUI context; it does not redirect the owner to another subsystem.

## Information architecture

Detailed visual work must pass one of the governed Yggdrasil routes before implementation. Exact
shipped-pattern reuse may use an independently reviewed `yggdrasil-constrained-reuse.v1` provenance
receipt; novel, mixed, or unknown scope must pass the live Yggdrasil design-system gate and produce
the separate live handoff receipt. devUI has three connected owner views, not separate capability,
work, agent, Cockpit, CKM, Signboard, and receipt products:

1. **Overview** — the three zones: Now, Needs you, and Ready to try, including the optional
   read-only SoI Evidence View lens over a named Product/Runtime SoI scope.
2. **Focus** — one selected item with its capability context, work chain, evidence, gaps, sources,
   and progressive technical detail.
3. **Command and receipt** — exact proposal/preview, lawful owner controls, live progress, terminal
   result, and reassessment, all attached to the same selected item.

Capabilities, work, evidence, and receipts are lenses within these views, not additional top-level
modes. Moving from overview to focus to command and receipt preserves the selected item,
goal, scope, evidence, and owner-facing state.

### Nine-layer Builder System experience map

The target owner journey makes the Builder System legible without creating one lifecycle or
source model. The table describes the target; not every view or action is delivered. Each row names where the layer is encountered, where its evidence is
inspected, where a legal consequence may be proposed or receipted, and which existing source still
owns the fact. Builder System Control is a navigation-only sibling root: it may orient across every
layer, but it never inherits the selected Focus subject or joins its authority.

| Process layer | Overview | Focus | Contextual Command/Receipt | Builder System Control | Source owner and next legal step |
| --- | --- | --- | --- | --- | --- |
| **Intent** | Shows why a source-owned subject matters now, or that intent is absent/unlinked. | Keeps the exact need, outcome, constraints, and governing reference with the stable subject. | May preview a disposition only from current source bytes; changed intent withdraws the preview and affected proof. | Shows intent coverage and missing/superseded links across the Builder System. | Owner docs, ADRs, explicit decisions, and Issue context own intent; continue through the applicable discovery, docs, or Issue route. |
| **Docs/spec authority** | Exposes the governing source and freshness as orientation, not copied authority. | Reveals normative, target, proposal, and historical roles with exact source links. | Routes proposed authority changes through the existing docs/design promotion and PR boundary. | Orients over document role, owner, lifecycle, freshness, and explicit gaps. | Repo owner docs and accepted ADRs own the claim; continue through docs governance, authoring, or a source-anchored Issue. |
| **Contract/backlog** | Shows bounded work and honest ready/blocked state without making Project state authoritative. | Presents the Issue contract, exclusions, dependencies, and `Verify:` ledger for one subject. | Starts only an existing governed pickup/delivery route and returns its receipt. | Shows contract coverage and malformed or missing contracts without becoming a backlog. | GitHub Issues and canonical validators own executable scope; readiness repair, claim, or explicit deferral is next. |
| **Routing/claim** | Shows that work can continue, is leased, or is collision-blocked in owner language. | Exposes exact claim and branch/worktree evidence only under deeper detail. | Offers only transitions admitted by the owning dispatcher/workflow and returns readback. | Shows adapter/capability coverage and route deviations from declared policy. | Dispatcher leases plus GitHub labels and receipts own coordination; `issue-to-code` or the owning workflow decides next. |
| **Execution** | Shows active work, safe continuation, or a typed system stop without making agents navigation. | Keeps worktree, worker, run, and provider observations subordinate to the selected subject and explicit correlation. | Presents legal controls only through the authenticated action boundary; every effect returns existing workflow evidence. | Shows bounded execution capabilities and observed routes, never provider sessions as work identity. | Git/worktree, DDO, BuilderOps, and workflow receipts own execution; the existing reducer/workflow transition is next. |
| **Verification/evidence** | Separates fresh, partial, stale, refused, and unknown proof from completion. | Preserves AC-to-`Verify:` evidence, exact SHA, CI/review state, freshness, and limitations. | Returns the terminal receipt into the same subject context; no success is inferred from a partial signal. | Shows assurance coverage and explicitly correlated deviations without inventing severity. | Tests, CI, review, GitHub/Git readback, and receipts own proof; repair, re-review, merge, or remain blocked. |
| **Closure/spec feedback** | Distinguishes merged, delivered, available, **Ready to try**, tried, and accepted. | Shows closure attribution, owner-doc outcome, supersession, and remaining feature validation. | Returns merge/closure and post-merge writeback receipts before another governed step. | Shows whether routes closed their Issue, docs, and transition-debt loops. | GitHub closure, dispatcher completion, parent validation, and post-merge receipts own closure; unresolved feedback returns to its source. |
| **Learning/improvement** | Surfaces only bounded, source-linked improvement signals affecting the current picture. | Shows divergence, evidence, disposition, and owning upstream artifact. | Routes through existing LearningSignal, retrospective, promotion, Issue, or discard paths; never runtime/user memory. | Orients over learning and TCD coverage, missing dispositions, and reevaluation evidence. | BuilderOps learning records and governed repo writeback own Builder learning; capture and disposition is next. |
| **Human Exception** | Uses **Needs you** only for a named owner-authority category; technical uncertainty stays in **Now**. | Presents one stable decision brief with evidence, options, consequences, safe default, and affected scope. | Binds only the exact authorized choice and returns the owning workflow's receipt; no answer preserves the safe block. | Shows exception coverage and unresolved authority gaps without creating an owner inbox. | The owner-decision or operator-gate contract owns the decision; answer, remain blocked, or resume the existing workflow. |

Cross-links preserve a typed return target (root, stable subject identity, and information depth) but
never carry provider payloads, classifications, command eligibility, or source state between roots.
Overview and Focus remain read-only until the separately authenticated command region admits an
exact proposal; a receipt returns to the same subject instead of creating a receipt product.

### DEVUI-OVERVIEW-BOUNDARY — server-declared read model

The first usable devUI increment is a server-declared, read-only Overview projection. It is a pure
adapter over `devui.composition.v1`, not a source reader or a browser classification layer. Its
contract version is `devui-overview-view.v1` and its output is rebuilt per request:

```yaml
contract_version: devui-overview-view.v1
authority: projection_only
composed_at: RFC3339
trust_frame:
  provider_states: [SourceState.v1]
  limitations: [Limitation.v1]
now: [OverviewItem.v1]
needs_you: [OverviewItem.v1]
ready_to_try: [OverviewItem.v1]
root_references: [TypedRootReference.v1]
soi_evidence_lens: SoIEvidenceReference.v1 | null
limitations: [Limitation.v1]
```

`OverviewItem.v1` carries one typed subject reference, a required nonblank source-owned
`display_label`, a server-declared zone, a source-backed reason for that placement, independent
source freshness/completeness/cardinality/linkage/refusal or withdrawal evidence, and typed
navigation references only. The label is source-owned presentation text, preserved byte-for-byte
through classification and withdrawal; it is not identity, authority, ranking, or navigation.
`subject_ref.source_id` remains the stable technical identity, while `reason` remains the
source-owned placement/why-now statement. It does not copy a Focus payload, a SoI payload, a
delivery run, or a Builder System Control payload into a shared object.

The admitted Cockpit working projection may add source-linked work context through the existing
evidence and limitations fields. An explicit capability edge is shown only when the capability
lane and a fresh, repository-bound docs source agree; the complete admitted docs reference set is
retained without assigning the edge to an arbitrary filename. A missing, stale, unavailable, or
unlinked docs source remains an unknown capability. A registered holder and observed work status are
descriptive source facts, separate from live session, lease, authentication, or permission
authority. A proposed next step keeps the mirror's own watermark and remains a proposal; its
freshness stays unknown unless that mirror supplies its own freshness evidence, and missing blocker
evidence is unknown. Flaws, unresolved position reasons, source withdrawals, and their independent
references, producer scope, evaluation scope, and read times remain visible. An absent proposal with
an old mirror watermark remains freshness-unknown as well. This projection does not infer maturity,
legality, execution permission, owner decisions, trial readiness, or blocker-free status.

The three zones have strict eligibility:

- **Needs you** requires an explicit named owner-authority category and its governing source
  reference. The only eligible categories are `irreversible_external_effect`,
  `security_privacy_cost_commitment`, `production_release_operator_action`, and
  `contradictory_source_authority`. Missing, unknown, stale, unread, unavailable, refused,
  unsupported, or unlinked authority evidence withdraws the classification; it is not an empty
  decision list or a technical decision.
- **Ready to try** requires a receipt-backed ready-to-try fact. Delivery, merge, Issue closure,
  availability, ready-to-try, owner trial, and owner acceptance remain independent facts; none is
  inferred from another.
- **Now** presents the remaining server-declared read situation without promoting technical blocks
  into owner decisions or treating degraded input as zero/empty.

The composer performs no source reads, I/O, network access, cache lookup, persistence, task/graph
or session operation, mutation, or browser-state classification. It preserves producer-exact
withdrawals and each evidence axis through composition. The visual evidence surface adapts its axis
layout to the rendered container and shows each axis once while keeping the source claim and its
metadata reachable. Inferred correlations are refused. Focus,
Product/Runtime SoI Evidence, delivery execution, and Builder System Control are separate roots:
links are typed navigation references, never joins or inherited state. A failed or unsupported root
withdraws only the dependent reference and leaves the remaining read view usable.

The optional `soi_evidence_lens` is a reference to the delivered bounded SoI Evidence View v0 proof;
it retains that proof's explicit Product/Runtime denominator and current/target claim horizons. It
does not classify Overview items or become a maturity, priority, or lifecycle authority.

This contract is a nonvisual prerequisite. A local GET-only route may expose it after its own
bounded implementation proof. A visual shell remains separately gated by accepted Yggdrasil design
evidence: either independently reviewed exact shipped-pattern reuse provenance or the live handoff
required for novel, mixed, or unknown scope. Neither a browser nor a shell may reclassify the server
result or add durable selection state.

The pure composer is implemented in `app/builderops/devui_overview.py`. It accepts only the
composition envelope, explicit producer evidence, and typed root references; without actionable
producer evidence it reports the affected **Needs you** or **Ready to try** classification as
withdrawn. This does not deliver producer enrichment or a visual shell; the admitted local GET
route rebuilds the composition and passes no candidates to this composer.

#### ARO-01 source-authority resolution (2026-08-10)

The owner authorized continued work only when explicit source-backed facts improve decision quality
with low cognitive load. The live source audit for Stage A found no existing serialized producer
contract that satisfies the Overview boundary for either zone:

| Overview fact | Current canonical source/field | Decision | Consequence |
| --- | --- | --- | --- |
| **Needs you** owner authority | None. The dispatcher Human Exception packet exposes only the coarse `failure_class`; it does not serialize one of the four Overview categories with a stable subject and governing-source reference. | No current owner is admitted. | The zone remains withdrawn; `agent:needs-human`, technical state, merge, done, closure, and generic terminal receipts are not substitutes. |
| **Ready to try** | None. No existing producer or receipt contract owns an explicit `ready_to_try` fact with subject linkage, availability, and freshness. | No current owner is admitted. | The zone remains withdrawn; delivery, merge, closure, availability, owner trial, and owner acceptance remain independent facts. |

This is a source-ownership result, not a new devUI authority. The existing GitHub → Cockpit →
`devui.composition.v1` chain may transport these facts only after a separately governed source
contract exists; it may not manufacture them or persist a replacement. Because no current source
was admitted, ARO-02 was superseded: there are no authorized facts for the producer chain to
enrich. Until a separately governed source contract exists, producers and the composer must
preserve the explicit withdrawal state.

#### FCA-07 composed acceptance evidence (2026-09-17)

The [composed acceptance harness and operator procedure](BUILDER_FACTORY_ACCEPTANCE/PREPARE_COMPOSED_OWNER_ACCEPTANCE.md#operator-procedure-and-live-plan)
exercise source-backed Focus/synthesis, exact hub Issue-delivery approval, the protected existing
workflow, independent effect readback and separate candidate-bound trial/decision receipts.
The read-only `app.builderops.owner_acceptance.read_owner_acceptance` joins current source evidence;
missing/stale/contradictory evidence or disconnection returns `incomplete`. Even complete fixture
evidence leaves live platform acceptance incomplete. No second repository is qualified, no visual
surface changes, and no live owner acceptance is inferred; #5399 retains those obligations.

#### FCA-02 source-backed owner facts and bounded handoff (2026-09-07)

FCA-02 defines the smallest source contract that may restore **Needs you** or **Ready to try**.
It adds no devUI store or lifecycle. The view may project a fact only when the named producer has
written it and the read envelope carries the same subject, candidate revision, freshness, and source
reference. A model explanation or a technical label can explain a fact; it cannot create one.

| Fact kind | Canonical producer and authority | Identity and revision | Authorization and readback | Invalidation and projection |
| --- | --- | --- | --- | --- |
| `owner_ask` | The existing authenticated action boundary, from `TypedCommandProposal.v1` / `DeliveryRequest.v1` and its `DeliveryPreview.v1`; a Human Exception is the owner-decision category, not the fact store. | `subject_ref`, proposal/request id, preview hash, source snapshot refs, and expiry. | The owner principal is checked by the action boundary. Read back the initiation receipt or typed refusal; `Start/Hold` is the first bounded confirmation pair. | Changed subject, scope, source, or expiry withdraws the ask. devUI may project the pending ask and its consequence of waiting only from the returned source. |
| `ready_to_try` | The deployment/verification owner, using an exact `DeliveryReceipt.v2` or equivalent BuilderOps deployment/readiness receipt. | Candidate source/image/config identity, target environment, verification revision, and receipt id. | The deployment owner proves health/read-only smoke, rollback identity, and absence of blocking evidence. Read back the receipt and current candidate identity. | A new candidate, environment, failed health/readback, or stale receipt withdraws readiness. Merge, Issue closure, availability, or a model claim never substitutes for it. |
| `owner_trial` | The existing authenticated BuilderOps service's separate [candidate-bound outcome contract](builderops/BUILDEROPS_VAULT_OBJECT_MODEL.md#candidate-bound-owner-outcome-contract-fca-09), implemented by FCA-05/#5404; withdrawn until the writer and source admission are verified. | Exact subject/repository, candidate source/image/config, environment/readiness receipt, profile/AC revision, owner confirmation and observation time. | Only an authenticated, explicitly confirmed owner submission records `tried` or `unable_to_try` plus the bounded observation/limitation refs. Read the immutable outcome receipt and current source binding. | Changed binding or unavailable evidence withdraws current trial projection; the old receipt remains history. Trial does not decide acceptance. |
| `owner_acceptance` | The same separate outcome writer with `fact_kind: owner_acceptance`; ADR-0065 supplies no acceptance authority. | The complete candidate/environment/readiness/profile/AC binding, exact criterion scope, owner confirmation, decision time and predecessor/trial refs. | Explicit owner `accepted`/`rejected` only. Whole-profile acceptance requires all required criteria and the matching current `tried` receipt; rejection can explicitly have no trial. | Changed candidate/profile/authority/limits or a corrected trial withdraws current acceptance. Corrections require new owner confirmation and append-only source lineage; timestamps never settle conflicts. |

All four facts use existing source records and receipt carriers. A receipt is append-only, carries
`source_refs`, an actor, the exact subject/candidate revision, and a supersession or withdrawal
reference where applicable. Retention follows the owning source and receipt policy; devUI keeps no
second copy. On restart, the view rereads the source-owned current receipt chain and binding, and returns the
prior fact, withdrawal, or honest unknown. Equal replay recovers the source receipt; competing
submissions cannot be settled by the view. Post-write projection failure leaves the committed
outcome intact and the view unavailable until source readback/rebuild succeeds. It never redispatches an action from regenerated text. An ambiguous
launch remains `ambiguous` with its governed recovery/readback path and creates neither a trial nor
acceptance fact.

The first admitted non-DDO handoff is the existing Start Model Inquiry path. The proposal names the
exact question artifact, source refs, destination workflow, expected receipt, expiry, and explicit
non-effects. The authenticated action boundary performs the one launch; the artifact-first workflow
returns `inquiry_id`, `final_state`, `terminal_receipt_id`, and `human_readable_report`. A provider
turn, transcript, model id, or LLM summary is provenance and explanation only.

The owner-facing examples therefore remain distinct:

- a genuine decision is a fresh `owner_ask` with an exact proposal and owner consequence;
- a technical wait is a missing, stale, contradictory, or unavailable source and stays **Blocked by evidence or system**, not **Your decision is needed**;
- deployed-but-untried is a current `ready_to_try` receipt with no `owner_trial`;
- owner rejection is an explicit `owner_acceptance` receipt with outcome `rejected`;
- a changed candidate withdraws prior try/acceptance projections and current readiness while preserving historical receipts; and
- an ambiguous action start remains ambiguous and is never retried by the projection.

#### ARO dependency/status truth

ARO-02 / [#4743](https://github.com/RasmusTho/agentic-pkm-mvp/issues/4743) is superseded by the
accepted no-source decision: there is no producer enrichment to implement until a separately
governed source contract exists. ARO-03 / [#4744](https://github.com/RasmusTho/agentic-pkm-mvp/issues/4744)
exposes the existing `devui-overview-view.v1` composer through the admitted local GET route.
The bounded #4834 adapter derives **Now** candidates only from the same composed, trusted Cockpit
`working` payload; it adds no owner, delivery, readiness, or navigation fact. The route preserves
the composer's `classification_withdrawn` limitations for both **Needs you** and **Ready to try**,
rather than fabricating facts or measured-empty claims.

### DEVUI-FCP-BOUNDARY — Focus and Conversation Port

#5522 serves the existing read-only Focus contract at the independent managed listener, reached by
Overview's server-supplied selected-Issue locator. It reads only that exact configured repository
Issue, preserves unavailable/unsupported sources, exposes no synthesis or command route, and returns
to a freshly read Overview. Candidate/asset diagnostics and the actual standalone browser matrix
establish repository behavior. They do not satisfy deployed final-main proof, live source
qualification, full Dev System health or the owner pilot retained by #5181/#4749/#4741.

The first Focus slice is subject-centred. Its subject is exactly one stable GitHub Issue or one
capability reference whose owning document gives it a stable identity. Focus does not accept a
provider session, transcript, worker, PR, free-form search result, or CKM-only capability identity
as its primary subject.

For GitHub Issue subjects, the read projection compares the repository component without case
while retaining the requested stable subject and exact source receipt lineage. Both owner-ask and
owner-outcome joins use that identity rule; a different Issue or repository remains unrelated.
The finite managed browser regression matrix covers complete, readiness-only, ask-only,
unavailable, invalid-receipt and unrelated-source states at desktop and narrow widths. It proves
synthetic repository behavior through the existing listener and source transport, without claiming
live source qualification or owner acceptance. Missing or invalid outcome evidence withdraws that
claim while the selected Issue and an independently admitted ask remain usable.

A fresh, available, complete and linked measured-empty evidence read supports a ready Focus
context with its original timestamp and read watermark. Empty cardinality remains separate from
freshness: stale or unknown-timing empty reads keep the context partial, and unusable governing
sources retain their blocking state. Context readiness does not change the independently declared
next legal step or grant permission to act. The finite evidence-state browser matrix also proves
these distinctions through the managed listener, composer and existing shell with synthetic
source-read inputs.

Focus presents, in this order:

1. owner intent and why this subject is in view;
2. the governing source and any subordinate source references;
3. current evidence and explicit gaps;
4. delivery or inquiry receipts that are actually linked to the subject;
5. material risks and limitations;
6. the next legal step, its governing workflow, and who may take it; and
7. execution observations only when an owning source supplies an explicit correlation.

An execution observation never becomes work or delivery truth because its provider, timestamp,
repository, branch text, or prose resembles the selected subject. An observation without an exact
governed correlation whose authority identity matches the selected subject is rendered as
**unlinked** or omitted from the default Focus view. The same subject-authority check applies to
linked receipts. devUI does not infer or persist that link.

The **Conversation Port** is a contextual region of Focus, not an agent or session browser. It
creates a bounded, hash-addressed `ConversationContextPack.v1` and opens or exports that pack to an
external Codex or Claude interaction. The provider may reason over the pack and return a
disposition, decision brief, plan, inquiry recommendation, governed workflow route, or no-action
result. Provider turns, transcripts, session identifiers, usage, and model metadata remain
provenance. They do not authorize work, delivery, repository mutation, or a durable disposition.

Before any durable consequence, the conversation must yield a `TypedCommandProposal.v1` bound to
the exact context-pack hash. The proposal names exact inputs, source references, destination
workflow, expected side effects and explicit non-effects, approval rule, freshness expiry, expected
receipt, and one confirmation pair: **Start/Hold** for initiating a workflow or **Apply/Hold** for
applying an already governed change. Changed inputs, sources, destination, or freshness invalidate
the preview. Conversation prose is never an executable command.

The first and only command admitted by this slice is **Start Model Inquiry**. Its preview routes the
exact question artifact through `.codex/skills/start-model-inquiry/SKILL.md`, uses **Start/Hold**,
and expects the existing artifact-first terminal response fields: `inquiry_id`, `final_state`,
`terminal_receipt_id`, and `human_readable_report`. It creates no GitHub Issue, repository change,
delivery run, CKM claim, or provider-session authority. An ambiguous launch outcome is shown as
ambiguous, preserves the governed lock/staged-question recovery posture, and is never retried by
devUI.

The local-only devUI read admission is not action authentication. **Start** remains unavailable
until the separately authenticated action boundary binds the owner principal to the exact proposal.
The destination must also persist a proposal-scoped operation key in the existing Model Inquiry
artifacts and return the prior inquiry/receipt or an honest active/ambiguous readback on replay;
single-flight locking alone is not refresh-safe idempotency. This adds no devUI task store.

This slice does not deliver an embedded chat runtime, transcript store, provider-session discovery,
global session view, direct GitHub or repository mutation, generic command language, or parallel
task store. The external provider interaction can be unavailable or unsupported without degrading
the read-only Focus view.

### DEVUI-BSC-BOUNDARY — Builder System Control lens

**Builder System Control** is a separate control-oriented lens for the Builder System itself. It is
not a tab, evidence group, or command region inside a capability/Issue Focus canvas. Entering it
replaces the subject context with an explicit Builder System scope and a distinct header; returning
to Focus restores the prior subject without carrying control-lens claims into that subject.

The lens orients the owner to:

- governing documents, their role, authority, owner, lifecycle, and freshness;
- skills as versioned workflow adapters whose contracts bind their inputs, outputs, triggers, and
  authority limits;
- MCPs, connectors, scripts, and CLIs as bounded capabilities owned by workflows, never policy
  owners;
- policy and source coverage, freshness, drift, exceptions, measured-empty observations, and
  unknowns; and
- explicitly evidenced deviations between intended governance and observed delivery routes.

The lens may link to a stable Focus subject or route the owner to an existing governed workflow. A
later slice may present typed command proposals, but each proposal must still cross the workflow's
existing approval and receipt boundary. The lens does not decide policy, advance workflows, persist
tasks, reconcile source truth, invent correlations, or become a source of truth. It is a
read-time/rebuildable orientation and deviation projection over existing owner documents,
BuilderOps records, live delivery evidence, and bounded capability declarations.

Focus and Builder System Control therefore share presentation primitives and evidence-state
semantics, but not primary identity, navigation state, authority, correlation, or command scope:

| Concern | Focus + Conversation Port | Builder System Control |
| --- | --- | --- |
| Primary identity | One stable Issue or capability | One explicit Builder System governance scope |
| Owner question | What does this subject mean, and what is its next legal step? | Is the Builder System governed and operating as intended? |
| Evidence | Subject-governing and explicitly correlated sources only | Governance sources, capability declarations, coverage, and route observations |
| Conversation | External reasoning over one hash-bound subject pack | Not part of the first slice |
| First command | Start Model Inquiry through the existing skill | None |
| Prohibited authority | Work/session/task/delivery authority | Policy/workflow/task/source-of-truth authority |

The Focus-side boundary lives in `docs/DEVUI_FOCUS_CONVERSATION_PORT/README.md`. The detailed
control-lens source, state, coverage, deviation, interaction, and sequencing contracts live in
`docs/DEVUI_BUILDER_SYSTEM_CONTROL/README.md`. Both preserve their target contracts. Issue #6080 delivers only the bounded managed read-only BSC
navigation page/API described in the control-lens specification, using independently reviewed exact
shipped reuse; broader assurance inventories, commands and live acceptance remain targets.

### DEVUI-SHAPING-BOUNDARY — pre-subject shaping (gap open, resolution withdrawn)

This boundary records an open gap and no accepted resolution. No contract, route, code, or UI is
delivered for it, and no other boundary in this document depends on it. The gap was found by the
2026-09-21 owner-experience design pass, whose novel scope passed the live Yggdrasil design-system
gate. The one candidate resolution that pass judged testable was put to the owner at Gate 1 of #5606
and **withdrawn on 2026-09-21 owner observation**. No child slice was filed and none is ready.

The gap is that every delivered and specified owner surface begins at a stable subject. Focus admits
exactly one stable Issue or capability reference. `ConversationContextPack.v1` carries a required
`subject_ref` and is opened from a valid Focus subject; it is immutable once hashed and expires with
its sources. The owner loop begins earlier, at an intent or need that has no subject yet. devUI
therefore has no lawful place for the work of turning a need into something the rest of the chain can
accept, and must not acquire one by creating a persistent intent store, a parallel intention type, a
second task system, or a transcript store. That prohibition is unchanged by the withdrawal and binds
any successor.

The withdrawn resolution proposed a surface of fixed positions — the need, the affected product or
factory context, the constraints that must hold, options with their consequences, known gaps,
acceptance intent, and the proposed next step — which the owner filled progressively, each position
carrying an owner-written, source-cited, or model-proposed origin, and whose exit stayed unavailable
until the owner had written the required positions. The owner rejected it as over-specified against a
stated operating model in which an agent authors approximately 99% of the material and the human
intervenes in approximately 1% of cases. Under that model owner authorship is the exception, so an
exit gated on owner authorship stops being a safeguard and becomes a requirement that the owner
perform the drafting by hand, and the cost the resolution already acknowledged — that shaping
produces a document change — falls on the party least able to absorb it.

The withdrawal is of that resolution, not of everything it contained. Recorded as unresolved design
input, admitted here as neither accepted contract nor shipped truth:

- A transient composition whose durable form is an existing owner document and its normal review
  chain remains the cheapest known exit, and it was not what the owner rejected. It is cheap
  precisely when an agent, not the owner, produces the draft.
- Per-claim source state is distinct from an authorship precondition. A stale cited source
  withdrawing only the claims resting on it, and blocking an exit whose acceptance intent binds it,
  is a correctness property that holds regardless of who authored the claim. An exit blocked because
  the owner has not written enough is the authorship gate that was rejected.
- Honest degradation is likewise independent: model-derived material is withdrawn rather than
  replayed, substituted, or fabricated when model access fails.
- Acceptance intent, wherever it is authored, must take the form the governing Issue will carry,
  because the delivered source-declared acceptance-criteria projection is the only admitted carrier
  into Focus.

No successor resolution is recorded here. Any successor must start from agent-authored drafting with
rare owner intervention rather than owner-authored positions, must hold no subject, admit no command
and reach no external effect, and must be put to owner observation before it is written into this
document as a resolution. A later slice may hand a completed draft to Focus, the Conversation Port,
or Builder System Control only through the stable reference its owning document creates.

### Visual composition hypothesis (pre-handoff)

The following is a candidate composition brief for the governed Yggdrasil design handoff, not an
accepted visual contract. The binding contract is the information behavior: preserve the selected
subject and goal, expose situation → meaning → next step, keep evidence and provenance reachable,
and make authority-bearing actions visually distinct.

For the connected Stage A Overview → Focus → return scope, #4746 may accept an independently
reviewed `yggdrasil-constrained-reuse.v1` receipt only after #4834 has merged stable source-owned
**Now** fixtures and the delivered #4768 admitted Focus API fixtures have been re-read. That receipt
must map every visual and interaction decision to exact shipped Cockpit patterns and accepted token
declarations, list every allowed layout or interaction transformation, normalize external font
imports to a hash-bound local-system-font/no-egress subset, and cover the complete state and
accessibility matrix with zero novel visual language. The exact-reuse route described here was
accepted by #4746 for the merged #4836 shell on 2026-08-30, after the required independent review
and exact-ref browser evidence. This section remains a pre-handoff hypothesis and does not itself
carry the receipt.

If any proposed or final delta is novel, mixed, or unknown, or lies outside the reviewed reuse
envelope, the live Yggdrasil design-system gate remains mandatory. Only that live route may revise
geometry, proportions, components, typography sources, motion, icon language, or interaction class.
No visual implementation may treat this sketch as final before its applicable governed receipt
exists.

The candidate cockpit is asymmetric rather than three equal dashboard columns. **Now** is the wide
situation field because it carries the system model. **Needs you** is a compact, high-salience
decision rail. **Ready to try** is a compact result rail below it. A calm trust frame spans the top
and states when the picture was assembled, which sources are degraded, and which claims have been
withdrawn. Source health must not compete visually with actual owner decisions.

```text
┌──────────────────────────────────────────────────────────────────────┐
│ Trust frame · when this picture was assembled · material blind spots │
├───────────────────────────────────────────────┬──────────────────────┤
│ NOW — primary situation field                 │ NEEDS YOU            │
│ what is moving · blocked by system · next     │ one decision at a time│
│                                               ├──────────────────────┤
│ stable work/capability rows                   │ READY TO TRY         │
│                                               │ result · how · limits │
└───────────────────────────────────────────────┴──────────────────────┘
```

In the candidate interaction, selecting any row opens one focus canvas inside the same shell. The
selected subject remains named in a persistent context header. The main region explains situation,
meaning, and next step; an adjacent evidence region exposes capability evidence, work chain,
receipts, provenance, and then technical detail. This avoids making the owner alternate between a
summary screen, a decision screen, and a source screen to understand one choice.

The contextual command region occupies one stable place in the focus canvas and changes role
without changing context: no lawful owner action → proposal/preview → exact approval → live run and
legal controls → terminal receipt and try guidance. Read-only analysis and source links remain
visually distinct from authority-bearing actions.

The candidate narrow-layout behavior stacks the same regions and keeps the same names, item
identity, information depth, and evidence order. Narrow mode must not collapse into a technically
different product or require a horizontal delivery graph.

### Governed unified-journey interaction handoff

This is target-state interaction guidance for the unified Builder owner journey, not a claim that
its entire route or owner acceptance is delivered. The scope is `mixed`: it reuses existing
Cockpit trust/evidence patterns and explores unified-root navigation and subject-bound return.
The [static research prototype](https://claude.ai/design/p/63da80e9-6d43-47c1-b400-10f4b1cb4199?file=prototype.html)
is illustrative and private; it cannot execute commands or establish runtime truth. Its disposition
for this Issue is supporting design input, subject to review and the normal PR authority crossing.

Yggdrasil design handoff receipt: exact live **Yggdrasil Design System** ID
`f2b13410-af14-4875-8029-445352123f57`, explicitly selected at project creation; binding source
`companion-ui/companion-app/colors_and_type.css`, version `2.2.1`, live and repository SHA-256
`edbc81c77209b5274b26b5e827191f95595f20d6bc5a97a17f7dd8751a774ba2`; token parity **pass**.
The project's local type fallbacks remove external font imports; the original live and repo sheets
are the byte-matched sources. Card and button grammar was adapted from the live previews; the
system supplies no importable component library. BuilderOps `PromotionIntent`
`prom_20261107173444_0cfe0e17` and review disposition receipt
`receipt_20261107173901_a87f46d8` record accepted input to the PR, not owner trial or authority
writeback. Project readback: prototype etag `1794072900051470`, SHA-256
`c20c21160dc40d6c06e53582b2901b661edd4225e638b92c8ff71290380e9ebc`; README etag
`1794073115514232`, SHA-256 `81d32db45845bdfa0d6ba3f990c020a4b6c6b145da44b5d84ad88357d12b5ec3`.

The interaction contract is:

1. **Enter through Overview.** The trust frame and three zones show server-declared source states.
   Selecting an item opens Focus; selecting Builder System Control changes to the separate
   `builder_system` root rather than opening a Focus tab.
2. **Preserve stable subject context.** Overview -> Focus -> deeper evidence -> contextual
   Command/Receipt retains one source-owned subject, goal, scope, owner-facing state, and typed
   return reference. Entering Builder System Control replaces that identity; returning restores it
   without importing control-lens claims.
3. **Disclose one evidence frame progressively.** Glance, Understand, Verify, and Inspect reveal
   more of the same evidence in a stable order. Narrow mode, 200% zoom, print, export, and
   JavaScript-off presentation preserve labels, state, evidence order, and source links; no mode
   may replace proof with a score or hide a material limitation.
4. **Separate reading from authority.** Navigation, source links, evidence expansion, and external
   Conversation Port export are read-only regions. A structurally and semantically distinct
   contextual command region may show no legal action, an exact preview, lawful live controls, or
   the terminal receipt. Buttons never classify authority in the browser.
5. **Return the receipt to the subject.** The terminal receipt replaces command/run content in the
   same region and leads with outcome, how to try it, missing proof, and limitations. Exact-SHA,
   CI, review, and closure evidence remains under Verify/Inspect; merge, availability,
   **Ready to try**, trial, and acceptance remain separate facts.
6. **Degrade by source, not by whole-screen failure.** Fresh, measured-empty, stale, unavailable,
   unread, unsupported, refused, unlinked, missing, conflicting, and not-assessed states retain
   source identity, freshness, affected claim, limitation, and next legal step. An affected region
   is withdrawn or read-only while unrelated healthy regions remain usable. Loading, empty,
   partial, blocked, and ambiguous-command states never look like success.
7. **Keep accessibility and device posture equivalent.** Desktop and narrow layouts preserve
   landmarks, heading order, keyboard order, focus restoration, screen-reader names, non-color
   state cues, minimum target sizes, and no focus trap. Print/export includes selected identity,
   timestamp, source state, limitations, and evidence links while omitting interactive controls.

The prototype was rendered at 1440×900 and 820×1180; widths 390, 720 (a 200% zoom
approximation), and 820 CSS pixels had no measured horizontal overflow. Twelve keyboard Tab stops
had visible focus; the accessibility tree exposed main, named navigation, and named links. Native
links and disclosure worked with JavaScript disabled. Print-media inspection showed readable text
roles, and a Chrome-generated PDF first page was visually readable. Remaining PDF pages and actual
paper output, full screen-reader operation, actual zoom, focus restoration, stable production fixtures,
and owner pilot remain unverified.
The illustrated state gallery is not proof of complete source-state coverage or implementation.

## Current state and target

The unified design research above is an illustrative artifact, not evidence that the complete
owner journey, action activation, BSC route, deployed source access, or owner pilot is delivered.
The existing connected Overview/Focus read shell and nonvisual providers are partial inputs; their
repository proof, live admission, deployed operation, trial, and owner acceptance remain distinct.

The managed Issue Focus read also carries source-declared Issue state and agent-label observations,
an exact-Issue supervised coding-agent handoff, and normal GitHub PR readbacks from that Issue's
timeline. It reads at most two timeline pages and five recently referenced PRs, including merged
PRs, and accepts only same-repository PRs with one unfenced canonical `Governing-Issue` marker for
the selected Issue. Source failures remain explicit while readable Issue context and independent
PR observations survive. Refresh rebuilds these observations without a cache.

This continuity uses the existing Focus evidence, receipt and next-step fields and unchanged
packaged presentation. The handoff's legality remains `unavailable`: sending its text to a coding
agent is an external supervised step that must freshly check the full contract, readiness, claims
and existing work. DevUI has not launched a worker. PR state, exact head and checks locations do
not establish passing checks, deployment, trial or acceptance. Authenticated in-UI Start/control
and the full owner feature loop remain undelivered.

Delivered now:

- the #5405 [second-consumer conformance harness and incomplete pilot procedure](BUILDER_FACTORY_ACCEPTANCE/QUALIFY_SECOND_CONSUMER_REPOSITORY.md#pilot-procedure-and-receipt-validator),
  exercising production hub/Bifrost admission/read/launch with external I/O substitutions. This is
  repository proof, not live transport/bootstrap, candidate preparation, authenticated M2 UI,
  consumer grants, operation recovery or owner acceptance;
- the #6080 managed Builder System Control page/API: Overview and Focus entry, separate system
  identity, typed return to prior Focus, candidate document/source-state orientation and explicit
  Inspect/recovery navigation. Original Companion assets remain unchanged; the managed package
  applies only reviewed navigation bindings. See [bounded navigation delivery](DEVUI_BUILDER_SYSTEM_CONTROL/README.md#bounded-managed-navigation-delivery-6080)
  and its constrained-reuse receipt. Repository proof does not establish live design, source
  qualification, VM102 deployment, owner pilot or acceptance;
- CKM core, query/snapshot contracts, and generated Development Overview;
- static, inert CKM Cockpit Direction B;
- the BuilderOps Cockpit join as a fresh, read-only work register behind Overview (its Product page
  `/cockpit` was removed in #7097);
- `devui.composition.v1`, a per-request projection that preserves
  independent Cockpit and CKM authority, snapshots, completeness, and typed refusals without
  persistence or mutation;
- `devui.discovery-projection.v1`, a pure source-declared discovery composer over the existing
  composition envelope that binds every item to its declared provider and preserves authority,
  provenance, lifecycle, typed degraded-source limitations, and source-bound read-only navigation
  without source I/O, a local registry, UI, or promotion action, delivered by #4985;
- `FocusView.v1` / `focus-view.v1`, a pure subject-centred projection with explicit correlation,
  delivered by #4694 / PR #4703;
- the bounded #5599 Overview continuation enriches trusted Cockpit working candidates through
  the existing evidence and limitations fields with explicit docs-linked capability when its
  repository-bound docs source is fresh, registered holder and observed work facts, source
  withdrawals, preserved flaws, and a mirror-watermarked proposed next step. These remain
  descriptive projection facts: they do not create maturity, legality, execution permission,
  owner decisions, trial readiness, or a blocker-free claim. This is repository proof only;
  managed-host, live-source, owner-pilot, and parent #4741/#5399 acceptance remain open;
- the addressed Issue Focus read now projects bounded source-declared Context/Scope, Acceptance
  Criteria and Verify text, Source Anchors, and Source Docs through those existing fields, with the
  Issue update version and body hash retained in each source reference, delivered by #5527. These
  declarations do not establish document reads, architecture applicability, per-criterion results,
  visual/pilot acceptance, or the M2 owner action/trial loop;
- admitted local GET `/api/devui/focus` for one stable governed GitHub Issue, rebuilding the
  delivered `focus-view.v1` projection per request without a root-payload join, persistence,
  command, cache, session, or browser UI, implemented by #4768 / PR #4771;
- `conversation-context-pack.v1` and its non-authoritative external disposition composer, delivered
  by #4696 / PR #4704; and
- the bounded, read-only SoI Evidence View v0 proof composer and immutable fixtures, delivered by
  #4710 / PR #4711;
- the pure `devui-overview-view.v1` server-side composer, which preserves missing producer
  classification as an explicit withdrawal rather than an empty owner or ready list;
- admitted local GET `/api/devui/overview`, rebuilding live composition once and invoking the
  delivered Overview composer with only trusted, source-ordered Cockpit `working` candidates,
  delivered by #4744 / PR #4772 and #4834;
- DDO-01 through DDO-04 fast lane, contracts, plan compiler, reducer, and WorkerRuntime seam; and
- BSC-01 through BSC-03 pure, nonvisual inventory, workflow/capability, and coverage/deviation
  composers; the [Builder System Control ledger](DEVUI_BUILDER_SYSTEM_CONTROL/README.md#current-to-target-truth)
  owns their partial scope;
- source-linked LLM-assisted owner synthesis, delivered by #5402 / PR #5413, with proposal-only
  output and explicit model-unavailable states;
- the #5468 / PR #5469 read adapter for an exact VM102 qualification/deploy/health chain, which
  can project bounded `ready_to_try` evidence for `devui_projection` and otherwise withdraws it;
- the #5404 source producers for exact pending inquiry Start/Hold asks, candidate readiness,
  explicit human trial and accept/reject receipts. The existing authenticated record service
  owns confirmation and atomic correction/replay; the
  [outcome owner](builderops/BUILDEROPS_VAULT_OBJECT_MODEL.md#candidate-bound-owner-outcome-contract-fca-09)
  defines its finite source profiles and transport. Overview and both Focus production readers
  re-read source lineage; deployed candidate, verification, readiness, trial and acceptance stay
  distinct. Missing source/permission, changed candidate/profile and corrected trial withdraw
  current claims without discarding historical receipts. No label or model output creates an ask
  or human outcome; no live writer grant or owner observation is implied;
- the #5476 / PR #5477 standalone managed DevUI listener and pure typed receipt producers,
  extended by #5520 with admitted BuilderOps API, bounded GitHub REST and immutable candidate-document
  reads in the managed Overview GET; #5522 adds the independent packaged Overview/Focus/browser
  journey with its exact managed reuse receipt. CKM remains unadmitted; the
  [runtime owner](BUILDEROPS_CONTROL_PLANE/README.md#managed-read-journey-admission) defines source
  configuration, withdrawal and separate live-source qualification; and
- the #5594 Overview/Focus owner-language presentation: known source and evidence fields use the
  owner vocabulary at Glance, while raw identifiers, timestamps, and unknown fields remain
  reachable under closed native details/summary disclosures. The disclosure controls reuse the
  accepted Cockpit keyboard/focus pattern; managed browser proof admits only the bound disclosures
  and existing route links, and rejects injected controls. This is a client rendering change only;
  it adds no source, schema, API, persistence, or owner-acceptance authority; and
- the #5595 Overview trust-frame presentation: the first paint is a compact source count with
  explicit source-declared refusals visible at Glance, while the complete provider state rows remain
  available under the existing native details/summary disclosure. Candidate and managed browser
  proofs bind the exact provider identities, order, cardinality, and trust-frame placement; this is
  repository evidence only and adds no source, schema, API, persistence, deployment, or owner-
  acceptance authority; and
- the BuilderOps API/PostgreSQL control-plane implementation and independent package boot.

> **#7097:** the Product API no longer serves `/api/devui/*`; the managed DevUI on its own Builder
> image is the only API. The Companion gateway described below still exists but has no Product
> upstream, so its DevUI pages report an upstream error until the gateway is removed
> (#7104, required before the next PROD deploy).

The production Companion transport prerequisite for the existing Overview and Focus reads is
delivered by #4841: `127.0.0.1:8113` loopback host publication, local-Host/no-forwarded admission,
an exact two-GET allowlist, and a fresh upstream request with no client identity or credentials.
The read endpoint is `http://127.0.0.1:8113/devui/overview`; #4841 is transport only: it adds no
page or asset route, and port `18000` remains direct API health/version diagnostics.
The #4836 must consume this transport unchanged contract was satisfied; the #4833 must verify its published candidate requirement was met, and the merged shell was verified by #4748 at final post-merge `main`
`M=c7c57300f2ec241778061078e7ad585454f0b880`.

The #4836 implementation candidate packages `/devui/overview`,
`/devui/focus?subject=...`, and their same-origin assets in the committed
`companion-ui/companion-app/companion_ui/workspace/devui_candidate` subtree. The pages are served
by the production Companion gateway only after the same local-Host/no-forwarded admission as the
two API reads. They add no FastAPI presentation route and do not widen the exact API allowlist.
Overview follows only the server-supplied typed Focus locator; Focus performs one fresh read for
that exact subject; return performs a fresh Overview read. Both pages are no-store, CSP-confined,
effect-free, storage-free, and render source text as text rather than markup. The candidate's
`yggdrasil-constrained-reuse.v1` manifest binds its complete subtree inventory and Git tree to exact
shipped Cockpit/token source objects and a closed transform set.

PR #5157 delivered the connected read-only shell in the repository after #4746 accepted the exact
constrained-reuse candidate and #4833/#4842 supplied exact-ref browser/accessibility evidence for
its pre-merge head. PR #5200 recorded that delivered owner-doc truth, and #4748 subsequently
authenticated the exact five-node proof at final post-merge `main` `M=c7c57300f2ec241778061078e7ad585454f0b880`.
That `M` is historical proof authority; any later owner pilot must use a fresh #4748 proof matching
the current `main` promotion ref and the receipt-sourced deployed SHA.
This remains delivered repository/proof truth, not production-deployed or owner-accepted UI truth;
#4749 owns the later deployment and owner-pilot gates.

Not delivered now: request/preview/authenticated approval in one owner experience; complete PostgreSQL
client-authority cutover; full live run controls; receipt-to-CKM reassessment in the unified surface;
provider conversation runtime; authenticated command preview/Start/Hold; the Builder System
Control whole assurance lens and command region; the pre-subject shaping surface, whose one candidate resolution was
withdrawn at Gate 1 of #5606 and which has no accepted contract; managed DevUI production deployment; owner pilot and live
candidate-bound owner trial/acceptance. The separate
[outcome contract](builderops/BUILDEROPS_VAULT_OBJECT_MODEL.md#candidate-bound-owner-outcome-contract-fca-09)
was defined by #5503 and its production writer/read transport implemented by #5404. Facts remain
withdrawn without actual source admission, exact candidate/readiness/profile and human grant.
Repository proof repairs the retained production-path gap; specification delivery alone did not.

The [2026-09-12 activation receipt on #5181](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5181#issuecomment-5647954880)
records source `c7a4da3a80a1108b269bd8e88c4535a17499290a` deployed in the dedicated BuilderOps
control-plane engine. That is component deployment evidence. The
[separate continuation readback](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5181#issuecomment-5647963371)
records the operator's stopped, unqualified DevUI posture without its typed qualification/deploy/health chain; it also
retains missing external SoI/model-service evidence, complete-system smoke, and the #4076 Linux
probe/Discord drill. Current-main browser CI is repository proof, not live VM access or #4749
owner acknowledgement. This operational report does not prove a code-level startup gate or a
source-connected served journey. GitHub #5181 owns subsequent operational movement.

The target turns the current cockpits and Signboard from competing owner destinations into internal
providers: Direction B stays an exportable/static evidence fallback, BuilderOps Cockpit supplies
the work view, Signboard supplies dispatcher-owned operational evidence, and the planned delivery
console becomes devUI's authenticated decision/run mode behind a separate trust boundary. Their raw
routes may remain available for diagnostics and recovery, but devUI is the normal owner entry.

## Owner-experience acceptance criteria

### First-repository milestone

The original first-repository contract is one owner, this hub repository, one named feature/Issue,
and one existing Builder workflow. Current v1 Issue-delivery repository support is hub-only and
FCA-09 retains VM102 admission alongside the bounded documentation source below; neither is a live M2 completion claim.
The separately requested bounded M2 target is exactly one Bifrost documentation candidate under
[FCA-ID-SECOND](BUILDER_FACTORY_ACCEPTANCE/README.md#fca-id-second--bounded-bifrost-documentation-delivery-target)
and [FCA-09-BIFROST](builderops/BUILDEROPS_VAULT_OBJECT_MODEL.md#fca-09-bifrost--non-image-documentation-candidate-target).
Versioned admission, separate consumer/workflow pins, exact hub tracking and per-effect authority,
complete-diff publication/merge checks and independent delivery projection are implemented by
#5586. #5587 implements the finite protected documentation profile/readiness producer, exact
delivery/candidate join and existing authenticated outcome path. Consumer preparation and live
source/profile admission remain pending. This repository support does not widen existing approvals
or prove native-app readiness; the Bifrost projection stays unavailable without its own current
protected source evidence. #5405 owns the separate consumed-seam conformance matrix and pilot plan.
Both scopes follow the accepted see → decide → act → verify functions: source-linked
intent, acceptance criteria and relevant architecture requirements; scoped external reasoning;
approval of one exact permitted action; actual delivery/readback; and the owner's trial and explicit
acceptance or rejection of the exact candidate against the applicable requirements.

This is the target M2 milestone in the [implementation plan](plans/DEVUI_IMPLEMENTATION.md#delivery-milestones).
Start Model Inquiry is an earlier integration exercise and retains its no-repository-mutation
boundary; an inquiry receipt is not a code-delivery or owner-acceptance receipt. The separate Stage A
pilot remains read-only. The [Factory Acceptance milestone](BUILDER_FACTORY_ACCEPTANCE/README.md#first-repository-milestone)
reuses the existing parent evidence surfaces and leaves full platform acceptance, second-consumer
qualification and #5399 closure requirements intact. Preparing the Bifrost source contract grants
no live operation or human outcome. Managed Overview/Focus activation must be demonstrated
separately: composed-library fixtures do not widen M1's selected-Issue read-only route. A bounded
Bifrost result contributes only its exact evidence to the full-platform target; it cannot close it.

### Full owner-experience target

- [ ] The first view answers Now, Needs you, and Ready to try without owner-side reconstruction.
- [ ] One selected item can be followed from overview to terminal receipt without product switching
      or recreating context.
- [ ] Focus is bound to one stable Issue or capability and shows intent, governing source,
      evidence, receipts, risks, next legal step, and only explicitly correlated execution
      observations.
- [ ] The Conversation Port exports a scoped hash-bound context pack externally without creating a
      transcript store, task store, inferred work link, or global session view.
- [ ] A durable consequence requires a fresh typed proposal with exact inputs, sources,
      destination, side effects, approval rule, expiry, expected receipt, and Start/Hold or
      Apply/Hold.
- [ ] Start Model Inquiry uses only the existing artifact-first workflow, produces its existing
      terminal receipt or an honest ambiguous outcome, and performs no GitHub/repository mutation.
- [ ] Builder System Control is a separate governance lens and cannot become a policy engine,
      workflow engine, task system, capability policy owner, or source of truth.
- [ ] The SoI Evidence View, when delivered, is a read-only Overview lens over an explicit
      Product/Runtime SoI denominator; it preserves typed source ownership, current/target horizon,
      independent source states, and evidence-vector components without a scalar maturity authority.
- [ ] Normal owner use never requires choosing or navigating to Cockpit, CKM, or Signboard; their
      source identity remains available only as progressive provenance and diagnostic detail.
- [ ] Each item shows one owner-facing state, why it is shown, what happens next, and whether owner
      action is legal.
- [ ] Glance, understand, verify, and inspect reveal progressively deeper information about the
      same item without dropping evidence or forcing a product switch.
- [ ] Technical source identifiers, timestamps, unknown fields, and evidence axes remain reachable
      under an explicit per-item disclosure while the default view keeps owner-language labels and
      material source warnings visible.
- [ ] Every claim names source, freshness, and whether it is confirmed, candidate, stale, unread,
      or unavailable.
- [ ] When owner intent, a governing decision, or an acceptance criterion changes, the selected
      context shows the superseded source, consequence for active work, and which exact verification
      or owner-validation evidence was invalidated or rerun; absent linkage remains explicit.
- [ ] CKM score or model proposal cannot start or prioritize work alone.
- [ ] Preview is read-only; approval binds exact request, preview, and acceptance profile.
- [ ] Technical blocking never appears as an owner decision without explicit authority category.
- [ ] A true owner-decision view presents one decision, a recommendation, viable alternatives,
      consequences, consequence of waiting, and the exact evidence/scope the action binds.
- [ ] Quantified summaries preserve counts or denominators and cannot replace source components
      with an unexplained aggregate score.
- [ ] Active runs can reconnect without duplicate workers or effects.
- [ ] The surface degrades honestly to read-only when the action boundary is unavailable.
- [ ] Terminal receipts show actual outcome and update CKM only as derived evidence.
- [ ] Normal owner flow needs no technical identifier.
- [ ] No persisted graph, parallel intent object, or second task/state system is introduced for the
      owner experience.
- [ ] The visual surface has accepted Yggdrasil design evidence — exact constrained-reuse provenance
      or the live handoff required for any novel delta — plus desktop, narrow/200%, keyboard,
      degraded, and many-at-once validation.

## Mechanism owners and related documents

- CKM decision: `docs/adr/ADR-0057-capability-knowledge-model-kvasir.md`
- CKM foundation and measurement limits: `docs/CAPABILITY_KNOWLEDGE_MODEL/README.md` and
  `docs/CKM_MEASUREMENT_AND_ACCESS/README.md`
- Static CKM surface: `docs/CKM_COCKPIT_DIRECTION_B/README.md`
- Live work register: `docs/BUILDEROPS_COCKPIT/README.md`
- Builder System process: `docs/development/BUILDER_SYSTEM_PROCESS_MAP.md`
- Delivery orchestration: `docs/DETERMINISTIC_DELIVERY_ORCHESTRATION/README.md`
- BuilderOps control plane: `docs/adr/ADR-0062-builderops-ecosystem-wide-enabling-system.md` and
  `docs/BUILDEROPS_CONTROL_PLANE/README.md`
- Model access: `docs/adr/ADR-0064-model-access-substrate.md`
- Temporal intention authority: `docs/adr/ADR-0065-builderops-temporal-intention-authority.md`
- Evidence synthesis: `docs/audits/DEVUI_ARCHITECTURE_2026-08-06.md`
- Intent–evidence governance synthesis:
  `docs/audits/BUILDER_SYSTEM_INTENT_EVIDENCE_GOVERNANCE_2026-08-10.md`
- Implementation order: `docs/plans/DEVUI_IMPLEMENTATION.md`
