State: Accepted target-state specification. #5056 amends the BuilderOps VM deployment posture: BuilderOps is rebuildable operational state, while backup/restore is deferred and non-gating. Parent validation hub #3788 remains `agent:blocked` while child slices are outstanding. BCP-01 is implemented in the development baseline by #3792/PR #3852; the repo/deployment contract for BCP-02 is implemented by #3790 and #5056; BCP-03 is implemented in the development baseline by #3789/PR #3929 (mechanism only, no cutover); BCP-04 is implemented in the development baseline by #3791 (client transport and gates only, non-authoritative); live authority activation remains forbidden until BCP-03 through BCP-06 complete.
Doc role: Specification directory
Authority: Owns the bounded task decomposition and cross-task invariants after merge. ADR-0062 owns the architectural decision; ADR-0010 owns the repo/BuilderOps authority seam; shipped owner docs win for current behavior.
Owner: BuilderOps governance / Architecture spine
Temporal class: Target-state implementation contract
Source of truth: ADR-0062 plus this directory for task shape and dependency order.

# BuilderOps independent control plane

Build a permanent API-first BuilderOps control plane as part of the cohesive Dev System runtime
home on TARS VM `bob-1` (VM ID `102`, formerly `vm102`), with one PostgreSQL operational authority,
independent deployment/trust lifecycle, API-only clients, durable outbox-based external effects, and scoped
review/merge execution. Then migrate every SQLite/file authority and remove BuilderOps ownership
from Product Runtime. The former Demerzel-only placement is superseded by this Bob-1/VM-ID-102
target; the
BCP task names and historical file paths remain for traceability.

### Host and system identity

The TARS/Proxmox host identity is `bob-1` on node `tars`, with VM ID `102`. The guest/system
hostname and logical Builder System / Dev System identity running there is `builder-system`.
Historical `VM 102`, `VM-102`, and `vm102` names remain in receipt and task identifiers for
traceability; they must not be read as the current Proxmox VM name. This mapping does not claim
qualification, residency, deployment, health, or SSH access.

This specification does not transfer product or delivery authority. GitHub Issues, PR head SHA,
required CI, review gates, repository protection, and GitHub merge results remain authoritative.

The BuilderOps specification follows the [RSC-01 continuity classification](../REBUILDABLE_SYSTEM_CONTINUITY/README.md#rsc-01-continuity-classification): retained human artifacts and document-backed governance receipts remain authority, BuilderOps machine state is rebuildable operational state, and its journals/leases/fences protect effects rather than human meaning. Missing lineage uses an inactive new fenced bootstrap and GitHub readback. Diagnostic dumps and optional backups are evidence/ergonomics only, never semantic authority or a mandatory restore proof. The historical restore-first/WAL proposal is superseded and not an active capability; deployment and total-loss recovery remain target-state unless their own receipts exist.

## Delivery status

BCP-01 is implemented in the development baseline by #3792/PR #3852 with the independent
PostgreSQL migration lineage, domain-neutral store port, atomic local task/transition/receipt/
idempotency/outbox transaction, fenced leases, crash-safe reconciliation, and explicit SQLite
migration/test adapter. BCP-02 (#3790) adds the independent scoped-auth service, migration-gated
BuilderOps Compose project, separate-engine preflight, immutable pins, authenticated probes,
secret-safe status/metrics, deploy/rollback receipts, and rebuildable local durability. Candidate
images and readiness deliberately have no WAL-G, backup service, recovery target, or restore gate.
This repository delivery is not a full production authority cutover: checked-in zero pins are
non-runnable placeholders. Dated independent component activation evidence is recorded below;
client migration, legacy import, privileged execution and Product Runtime route removal still
require their own BCP-03 through BCP-06 acceptance.

## Builder-system rebuildable deployment posture

BuilderOps is rebuilt from the repository, attested immutable control-plane and PostgreSQL images,
pinned configuration, and VM-local secret references. Backup and restore are deferred capabilities,
not candidate, migration, readiness, rollout, or closure gates. Rebuild preserves schema/migration,
authority epoch/fencing, no dual writer, loopback API, private authenticated ingress, health/readiness,
disk/WAL guardrails, and truthful receipts. Rollback selects code/config/image only and never rewinds
surviving database state. Manual `pg_wal` deletion, `pg_resetwal`, and reset/cleanup tools remain
prohibited.

## Complete Dev System VM-102 topology contract

BuilderOps, BuilderOps-owned providers, and Dev UI are one Builder System / Dev System for
placement purposes. TARS VM `bob-1` (VM ID `102`) is the intended cohesive runtime home for the
complete system, not a Dev UI-only deployment; `builder-system` is the guest/system identity on that
VM. This is a target placement contract: this document does not claim that the VM is qualified, that
any service is resident, or that a deployment occurred. A guest readback,
screen observation, or running default-engine container is not a deployment or qualification
receipt.

The inventory below is complete for the components currently named by the governing Issue. Each
row must be retained in `devsystem_vm102_component_inventory.v1`, including rows whose status is
`gap` or `unknown`; a missing row is not an acceptable omission.

| Component ID | Placement class | Owner / service or project | Identity, ingress, health, and lifecycle contract | Migration / rollback boundary | Current reconciliation state |
| --- | --- | --- | --- | --- | --- |
| `devui_projection` | VM-102 resident (target) | Dev UI owner; read-only projection component | Exact source SHA and image digest; internal authenticated GET-only path; `devsystem_vm102_health.v1` plus #4748 browser evidence; GitHub/BuilderOps remain authority | No local workflow state; no migration; restore previous image/config only | `gap`: no VM-102 Dev UI deployment receipt or candidate identity is proven |
| `builderops_control_plane` | VM-102 resident (target) | BuilderOps; PostgreSQL, migrations, API, worker, internal network, dedicated engine/context, service manager, epoch fencing, journal/outbox, health receipts; `builderops-control-plane` | Repository SHA and attested image digests; loopback API with private authenticated ingress and no Funnel; schema/epoch/fencing and BuilderOps receipts | Migration-gated; classify forward-only versus reversible; rollback pins compatible code/config/image and never rewinds authority data | `gap`: complete-system/client-authority qualification remains unproved; dated component-only activation under #5181 is separate evidence (see below) |
| `builderops_cockpit` | VM-102 resident (target) | BuilderOps Cockpit read-time join | Source-owned BuilderOps read path; authenticated internal access; health/version and freshness in component inventory; BuilderOps receipt lineage | Read-only projection; no independent state migration; rebuild from source and prior compatible image | `gap`: service/project and runtime identity not evidenced |
| `dispatcher_signboard` | VM-102 resident (target) | Dispatcher queue/claim/lease/activity providers and Signboard diagnostic projection | BuilderOps-owned API/read path, fenced lease evidence, exact source/image identity, health/readiness receipt; no local lifecycle authority | Lease/state migration only through BuilderOps contract; rollback preserves GitHub and BuilderOps authority | `gap`: complete VM-102 service and project inventory not evidenced |
| `ddo` | VM-102 resident (target) | Deterministic Delivery Orchestration plans, reducer, worker/effect boundaries, reconciliation, receipts | Source/image identity and authenticated internal boundary; reducer and receipt health evidence; BuilderOps journal/outbox lifecycle | Apply only governed, classified migrations; rollback compatible executor/config without replaying or rewinding effects | `gap`: runtime residency and version evidence not proven |
| `ckm_kvasir` | VM-102 resident (target) | CKM/Kvasir capability and evidence projections | Read-only source-owned projections with freshness/refusal semantics; exact candidate identity and health/version evidence | Rebuildable derived state; no authority migration; rollback to compatible image/config | `gap`: provider topology and identity not evidenced |
| `focus_conversation_port` | VM-102 resident (target) | Focus / Conversation Port read surfaces | Authenticated internal read boundary, source-owned references, exact image/source identity, health and browser/read proof where applicable | No local workflow authority; rebuild projection; rollback preserves external source authority | `gap`: runtime residency and version evidence not proven |
| `soi_evidence` | explicit external dependency | Product/Runtime-owned SoI Evidence provider consumed read-only by Dev UI | External source identity, freshness, refusal, and auth posture must be named; Dev UI cannot copy or upgrade its authority | Product/Runtime owns its migrations and rollback; Dev System only withdraws unavailable claims | `gap`: no fresh provider/residency evidence on VM 102 |
| `github_git_ci_delivery` | explicit external dependency | GitHub, Git, review, CI, merge, closure, and promotion/verification adapters | GitHub/repository/CI exact refs and head SHAs are lifecycle authority; any VM adapter is subordinate and credential-free in receipts | External systems own migration/rollback; deployment cannot replace or rewind their authority | `external`: never replaced by VM-local state; adapter placement remains an explicit gap |
| `model_service` | explicit external dependency | Model Access Substrate / model-service dependency | Provider identity, endpoint class, auth reference (never secret), health/version and degradation evidence | Provider-specific; no model data or credential migration in this contract; deployment withdraws unavailable capability | `gap`: no fresh evidence proves model service residency or reachability from VM 102 |
| `tars_proxmox_control` | explicit external dependency | TARS/Proxmox host qualification, deploy, health, and rollback control | Host/VM identity, ownership, private ingress, qualification receipt, and operator boundary; host key verification must remain strict | Host/VM operations stay with #5052/#5056 and operator controls; no guest contract authorizes host mutation | `gap`: no current qualification receipt binds host ownership and inventory evidence |
| `product_runtime` | intentionally non-runtime | Product Runtime and its data, credentials, routes, and lifecycle | No `pkm-*` project, Product credential, vault, or network identity on the BuilderOps engine/VM; separation must be evidenced | Product migrations and rollback remain Product-owned; never run them from this contract | `excluded`: separate authority class by design |

For every `VM-102 resident (target)` row, qualification binds the prepared service/project,
engine, source/image/config identity, ingress/auth contract, deployment owner, migration boundary
and rollback policy. Qualification records health/version as `not_observed`; deployment must
subsequently prove the installed identities and health must prove the observed health/version.
Preparation does not establish runtime residency or erase the inventory's live-evidence gaps. `gap` is a required state,
not permission to deploy or to infer residency. Runtime evidence remains an explicit `gap` until a
bound receipt proves it; transient screen, guest, or default-engine observations are not frozen as
contract truth.

## VM-102 evidence and receipt contract

The following receipt names are contract identifiers, not evidence that a receipt exists. Each
receipt is redaction-safe and binds its observations to the target VM identity and a timestamp;
deployment and health receipts additionally bind the exact candidate SHA, image digests, and
configuration fingerprint. `tars_host_qualification.v1` is only the repository-side candidate
policy receipt and cannot substitute for live qualification.

### Managed read journey admission

ARO-09 / #5504 owns this finite read contract. #5520 delivers source wiring and #5522
connects the managed Overview → server-supplied Focus → fresh Overview journey in the independent
Builder package. The listener remains `python -m app.builderops.devui_runtime` at
`http://127.0.0.1:8113`, with `builderops-devui` / `devui` on the dedicated `builderops` engine.
Its entire GET allowlist is `/devui/overview`, `/devui/focus`, `/devui/assets/yggdrasil.css` (the
generated CSP-compatible Yggdrasil token sheet, #5637), `/devui/assets/devui.css`,
`/devui/assets/overview.js`, `/devui/assets/focus.js`, `/api/devui/overview`, `/api/devui/focus`,
`/version` and `/healthz`. There is no wildcard proxy, Product bootstrap, Companion gateway boot,
external asset or browser credential.

The six managed assets are image-baked and checked against their complete addressed inventory
before source reads. Pages, assets and APIs carry the same source/image/config and asset-inventory
diagnostics; missing or changed asset bytes or candidate metadata visibly withdraw the journey.
Those diagnostics are inputs to independent image/config attestation, never attestation themselves.
The managed CSS is an exact committed variant with only `.limitations li{overflow-wrap:break-word}`
added to preserve complete limitation text at narrow widths. Its source-mapped `layout_reflow`
and complete candidate reuse evidence remain distinct from the unchanged historical Companion
assets, inventory/checker and #4833 five-node proof. The receipt is
[`devui_managed_reuse.json`](../../app/builderops/devui_managed_reuse.json); it claims no live design
selection or token parity. Any other visual delta needs its applicable governed design route.

Direct-loopback admission remains owned by `_local_request` and `create_app.admit`: immediate
loopback peer, exact `127.0.0.1:8113` or `localhost:8113` Host, and no forwarded identity.
Only the two Focus paths admit exactly one typed `subject`; all other paths reject queries.
Unknown paths and non-GET requests stop before source reads. Focus reads only its selected Issue
through the explicitly configured repository's admitted gh REST source, validates response identity,
and uses the existing pure Focus input/composer contracts. Repository comparisons use the existing
canonical identity while the selected subject and source URL retain their supplied spelling.
Foreign repositories and malformed source URLs remain refused. Other subject kinds remain unsupported;
Conversation Port and workflow transitions remain unavailable, and unrelated root/receipt/provider
observations are never joined. Issue-delivery facts are independently composed into Overview; the
pure Focus input adapter retains an injectable exact-delivery seam for bounded callers, but the
standalone managed Focus route does not scan the BuilderOps task root to populate it. Returning to
Overview performs a fresh root read.

The standalone browser tests establish local managed repository behavior and source/transport
failure handling. They do not qualify live sources, an operator tunnel, deployed final-main `M`,
complete Dev System health, or owner acceptance. Approved private authenticated operator access must
preserve the direct local origin; ingress provisioning remains an operator action. The historical
Companion-to-Product `8113`/`18000` path and #4835 Product credential prerequisite are not admission
for this independent listener. #5181, #4749 and parent #4741 retain their distinct qualification,
deployment, final-main browser and owner-pilot obligations.

The finite first-journey transport set is below. #5520 implements the source wiring in the
managed Overview GET. Repository proof of that wiring does not qualify a live source or grant
credentials. The existing source owners still decide whether the configured access is admitted.

| Source | Existing producer and first managed admission target | Present state and failure boundary |
| --- | --- | --- |
| Work / lifecycle evidence | Repository-addressed `BuilderOpsControlPlaneClient.list_tasks`, `get_task` and `get_receipt`, through the existing authenticated `/v1/tasks` and `/v1/receipts/{object_kind}/{object_id}` service contracts; compose source-owned Cockpit facts without changing their semantics | Implemented by #5520 through `devui_sources.read_managed_cockpit` and the existing pure Cockpit composer. The source service enforces `receipts:read`, `status:read` and addressed repository grants. Each GET brackets task/receipt reads with the explicitly configured authority epoch, checks task versions and repository envelopes, and withdraws inconsistent or over-cap collections. The partial Issue-work projection explicitly names well-formed tasks that supply no Issue subject. No legacy `read_cockpit_registry` direct-SQLite fallback or Product credentials. |
| GitHub / CI / delivery references | Existing `cockpit_github_plane.default_github_reader`, bounded REST via `gh`, for one explicitly configured repository; server-side credential custody stays with the existing source owner | Required when work/PR/check claims use it. #5520 packages `gh` in the Builder image and uses its existing REST pagination/timeout policy for the explicit repository. The optional source overlay supplies a fixed read-only host-owned gh configuration reference. Live credentials and source access still require qualification; no hub default, browser token, GraphQL substitution or inferred closed/merged readiness. Missing/refused/partial reads withdraw affected claims. |
| Feature intent and architecture documents | Existing `cockpit_docs_plane.read_docs_plane`, addressed candidate repository docs, capability YAML and issue-capability matrix with immutable source refs | Required for M1 intent/requirement inspection. #5520 bakes docs, capability YAML and the traceability matrix into the image, with a build-time repository/SHA and complete file-hash manifest. Every GET checks that exact candidate and file set before the existing docs reader runs. Missing or changed inputs withdraw the source; arbitrary document-root selection is refused. Missing docs cannot become empty requirements. |
| VM102 deployment evidence | Existing read-only `/opt/builderops/receipts` mount and `read_vm102_receipt_provider`, validated through the owner producers and retained `devui-runtime-prerequisites.json` | The retained independently composed managed evidence transport. It rereads each request and withdraws missing, stale, malformed, partial-update or mismatched candidate evidence. |
| CKM/Kvasir capability context | Existing local-only `CkmQueryService` and the separately owner-approved private snapshot transfer in #6194 | Managed Overview and Builder System Control may consume the fixed complete captured export under `ckm-single-operator-private-devui-v1`. The original local query policy remains intact; this admits no remote query or DB mount. Missing, stale or invalid publication stays a typed refusal and never an empty/complete source. |

#### Managed DevUI source observations

Overview and Builder System Control use the same read-only projection on each request.

- `docs-frontmatter` shows the admitted image revision and the latest UTC modification time
  among the document inputs actually read. The seven-day cutoff withdraws capability lanes.
  A newer candidate must pass the same repository, revision, file-set and byte checks.
  Opening the page does not renew the content watermark.
- `verification-runs` counts native v1 verification tasks for the configured repository after
  the bounded list and addressed versions agree inside one authority epoch. A complete zero
  is empty. Failed, partial, contradictory or malformed observations withdraw the count.
  Generic receipts retain their separate provenance. The inventory supplies neither a PR result
  nor the receipt join required to evaluate delivery without verification. Issue work keeps
  its own admission rules.
- `deploy-receipts` compares the BOB-1 DevUI component publication with the running source,
  image and configuration on each read. The row shows the recorded deployment time. Freshness
  describes the identity comparison. VM102 health and qualification use their own evidence.
  See [bounded DevUI promotion](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#bounded-manual-devui-component-promotion).

#### Private CKM publication and refresh

On Demerzel, use the existing admitted local BuilderOps source and the reviewed checkout:

```bash
python3 scripts/devui_ckm_sync.py publish
```

The command performs the existing complete read-only CKM query, then sends the bounded captured
envelope through stdin over the fixed `bob-1-builder-system` SSH alias. No VM password or manual
VM login is needed. Its reviewed fixed receiver requires guest `builder-system`, validates with
the actual non-root DevUI container on `unix:///run/docker-builderops.sock`, and only then atomically
replaces `/opt/builderops/receipts/devui-ckm-capabilities.json` with numeric ownership `0:101` and
mode `0640`. The existing receipt-directory mount is sufficient; no new mount or credential is
added. File and directory fsync complete publication. An older capture cannot replace a newer one.
Only status, content digest and capability count are printed by `publish`; `export` deliberately
returns the complete source envelope for operator inspection.

The installed DevUI image must contain this consumer before publication. Publication failure or
an uncertain SSH result requires inspection of that exact fixed source before retrying; it does
not authorize another target or fallback source. The runtime rereads the file for every Overview
and Builder System Control request. Original CKM snapshot identity/watermarks remain visible;
the trust frame also names private transfer capture and expiry. Repeat the explicit command after
source updates and before the 24-hour expiry when this context is needed. There is no scheduler,
automatic query retention or silent stale-data fallback. This bounded capability context supplies
no full-system qualification, deployment, owner trial or acceptance fact.

The source adapter retains observation time, immutable reference and typed refusal for each
provider; one optional provider failure must not erase healthy independent evidence. The existing
Cockpit source-state vocabulary stays unchanged; each managed source additionally carries its
transport outcome and repository/candidate/epoch provenance in the source snapshot. Task records
must already carry the Cockpit fields they claim. The bounded Issue-work projection accepts those
explicit fields, including the native `TaskRecord` mapping. Native `last_heartbeat_at` stays distinct from task
`updated_at`. The task API exposes the matching task lease's source-owned `updated_at`; the adapter
passes it as `lease_updated_at` to the existing latest-movement rule. Claim, heartbeat and terminal
lease activity is not relabelled as a heartbeat or an active lease. Generic leases sharing a
resource id cannot contribute task ownership or activity. The read provenance hashes the addressed
get-task observations, including lease changes since the collection read.

Generic CLI tasks and native verification
documents have no Issue/title fact for this lens: their addressed references remain explicit as
unprojected observations, and mixed collections retain only supported Issue facts with a partial
transport outcome. A wholly unprojectable collection withdraws the work count; malformed common
identity, repository, version or lease envelopes withdraw the collection. Neither case fabricates
a source-backed empty collection. Only explicitly addressed
`/v1/receipts/{kind}/{id}?repository=...` references in source-owned authority envelopes are read.
Generic receipts contribute hashed observation references, never inferred verification, readiness
or owner acceptance. The verification-run lens remains unavailable without its own run contract.
Task and receipt walks are bounded at 200 each; API reads use the source client's 15-second timeout
with no retry in this request-scoped projection. This cap does not guarantee source quota capacity:
the task phase consumes three epoch/list requests plus each task; an addressed receipt phase adds
each receipt read and one final receipt-epoch probe without reopening the admitted task snapshot.
The default 120-request/minute source limit therefore withdraws a 118-task read even with no receipt
reads; this P2 fanout limitation remains deferred, and source qualification must retain the actual
quota/refusal evidence. A rate-limited read cannot claim completeness. GitHub check failures retain the existing partial
per-head refusal; docs retain their own stale watermark. CKM availability is conditional on a valid
private snapshot; missing, stale or invalid captures retain an independent refusal. The first
read-journey implementation owns its bounded adapter/asset wiring and failure tests. Those owned
deliverables are not prerequisites for its own pickup. By contrast, a downstream harness consuming
that production seam requires it to exist. No target transport may be treated as live until its
existing source/auth owner and qualified runtime admit it.

#### M1 first-read qualification target

**The bounded implementation is delivered by #5543 from the #5540 contract; live qualification
remains unproven.** Release/operator admission and the full receipt chain below continue to apply.
Separately authorized source preparation and live observations must exist before this bounded claim
can be used. The outcome is one owner reading one real Issue from one explicitly configured
repository through Overview → server-supplied Issue Focus → fresh Overview at the managed local
origin above. It proves source-linked situation, declared intent, AC/Verify text and source-document
inspection for that Issue. It does not require a delivery launch, a model, an owner-question fact,
trial readiness, or typed per-criterion result correlation; absent facts remain withdrawn.

The consumed set is closed:

| Component/provider | Required first-read evidence |
| --- | --- |
| `devui_projection` | The existing `builderops-devui` / `devui` listener, all six managed assets and candidate-baked documents, unchanged GET allowlist and `_local_request` / `create_app.admit`; externally observed image/config and served document/asset inventories agree. |
| `builderops_control_plane` | Existing PostgreSQL authority, migration/readiness, API, worker and epoch/fencing on the dedicated `builderops` engine; source-owned repository grants, `status:read` and `receipts:read`, real Issue-bearing task and any explicitly addressed receipt reads. This does not establish API-only client cutover. |
| `builderops_cockpit` | The existing pure Cockpit read-time composition inside that same Builder image; no separate Cockpit service is introduced. Its work, GitHub and candidate-document inputs must have admitted provenance. |
| `github_git_ci_delivery` | Existing bounded gh REST reader, server-side credential custody and addressed repository/Issue/PR/check identity. GitHub remains lifecycle truth; no merge/readiness inference. |
| `tars_proxmox_control` | Applicable host identity, ownership and operator qualification for bob-1 / VM ID 102 / guest `builder-system`; private access, actual engine/project isolation and approved release execution. |

All twelve rows of the complete component inventory are retained. `dispatcher_signboard`, `ddo`,
`ckm_kvasir`, `focus_conversation_port`, `soi_evidence` and `model_service` are unconsumed by this
specific observation and retain their actual gaps; the managed Issue Focus route is not the
`focus_conversation_port` component. `product_runtime` stays excluded. Existing task-lease facts
come from the admitted BuilderOps task API, not a separate dispatcher store. An unconsumed provider
is not newly qualified, zero, healthy or complete. Making one required changes this bounded
contract first; no selectable profiles or implicit dependency discovery are added.

Before any affected install or read, the existing release operator must have evidence for the
exact host/guest identity, dedicated engine endpoint/projects and absence of a competing writer;
independently attested source/images/config; actual schema and migration classification; compatible
rollback knowledge (`available` with exact previous pins, or honest `no_baseline` with rollback
refused); and the applicable private ingress, promotion acknowledgement and Linux-probe gates.
The complete inventory and valid `builderops_vm_rebuild_activation.v1` remain prerequisites for the
control-plane boundary. No subset can stand in for that activation or for an operator prerequisite.
A host identity mismatch needs its own authorized reconciliation; this target never renames a host.
#4076 still belongs to its selected Product TEST target and Heimdal/Platform owners: it is neither
automatically waived where applicable nor converted into a Builder probe requirement. A required
Builder probe needs an admitted Builder target/config and its own real evidence.

Source owners must separately qualify the fixed read-only API token-file and gh-directory bindings
in `docker-compose.devui-sources.yml`, their custody, repository grants, epoch, API/gh reachability
and actual quota. Absent bindings or an empty/unprojectable task collection cannot pass. The image's
candidate document manifest and the selected Issue's immutable version/body hash must resolve their
source refs; unavailable intent/AC/documents are not empty requirements. The first read uses the
existing bounded source timeouts/caps and independent partial outcomes; it creates no credential,
network path, source transport or browser state.

#### Initial Issue work source before M2

The delivered producer is one explicit `task-import-issue` operation in the existing
`app/builderops/control_plane/client_cli.py` owner, with source normalization reused from
`app/dispatcher/sync_github.py::normalize_github_issue` and its repo-qualified `github_issue_task_id`.
The operation reads one
explicit repository/Issue through the existing gh REST source, validates the returned repository,
number, canonical URL, open/ready strict Issue contract, title, source version/body hash and
observation time, and constructs the native `TaskRecord` fields from those source bytes. It accepts
no caller-supplied Issue facts or arbitrary payload. A generic initial task creation, fixture,
model narration or hand-written TaskRecord cannot establish this provenance.

Structural readiness calls the same `classify_issue_body` current-contract eligibility verdict as
ordinary pickup, including scope/authority, current human holds and formatted technical-acceptance
requirements. It does not maintain a separate subset of those predicates. The importer's fixed
internal retained-source mode does not infer source-file availability from the validator's checkout;
it is not an exposed CLI/Ready-mutation bypass or file-availability authority. Source owners
and the independently observed candidate document manifest must establish that availability; missing
documents still refuse the observation.

The existing authenticated `BuilderOpsControlPlaneClient.transition_task` → service
`POST /v1/tasks/transition` → `PostgresBuilderOpsStore.commit_transition` path is the only storage
writer: initial `ready` creation, no lease/outbox/effect launch, current authority epoch, addressed
repository and existing `tasks:write` source-owner grant and delivery-manifest routing. The
importer binds the fetched Issue source ref/version/body hash to the stored TaskRecord and
transaction response, then independently reads it back with `get_task`. Source drift between fetch
and readback, foreign identity, stale epoch, missing scope, version/idempotency conflict or an
existing incompatible record refuses import; it never overwrites a claim or updates an active task.
An identical retry may reuse only the same verified transaction and exact source binding.

The generic service authenticates the write, not its Issue provenance or which client performed
it; CLI routing and a self-reported importer marker are not enforcement. For qualification, the
source owner must independently retrieve the selected Issue through the existing authorized gh
reader and the addressed TaskRecord through authenticated `get_task`. Separately, the source owner
must retain the observed authenticated transition request/response from source preparation: exact
request bytes or digest, repository/task/state, `receipt_sequence`, `recovery_lsn`, `operation_key`
and `replayed`, with observation identity/time. This is source-owner-observed exchange evidence,
not the importer's asserted summary and not a later transaction GET. Existing `get_task` does not
expose transaction/idempotency metadata and the receipt API does not expose task-transition
receipts; neither endpoint is extended. Retained source packets bind the separate exchange and
fresh readback observations. The bounded validator compares native task fields, canonical
repository/Issue identity and source version/body hash against the independent GitHub bytes and
retained request, and checks the response's repository/task/state binding. A missing observed
response cannot be reconstructed from the task row. Missing independent evidence or disagreement
refuses qualification; the row, response identifiers or importer's own assertions alone can never pass. This proves
the real Issue binding, not a server-attested importer identity, and requires no new write scope or
service enforcement point.

This producer is a separately authorized source preparation write, outside the GET-only journey.
It neither claims the Issue in GitHub nor launches M2, and does not move labels, acquire task leases,
start a provider session or emit an outbox action. No `PullSyncAdapter`/local SQLite import,
legacy reconciliation or generic task-creation fallback is allowed. Until this bounded producer is
separately admitted and has supplied a real record, the first useful read stays unqualified.
M2 is not needed to seed M1; later task claim/heartbeat/completion remain with their existing owners.

#### First-read candidate and observation boundary

The existing Builder release authority explicitly selects immutable merged candidate `M` from
`main`, eligible under the governed startup/promotion contract with current required delivery
checks and an authenticated candidate-pair receipt. A PR head, mutable branch name or self-reported
`/version` is never the selection authority. The deployment host re-verifies the exact attestation
immediately before an authorized deployment; an earlier runner result is not transferable.

The bounded claim binds repository, `M`, image digests, DevUI config fingerprint, the complete
asset/document inventories, inventory/activation evidence, exact served origin/routes, admitted
source repository/epoch/grants, selected Issue/version and each evidence observation/digest. Fresh
applicable managed-browser proof must address that same `M` and origin; historical Companion proof
alone is insufficient. An unrelated later `main` commit does not by itself invalidate this selected
candidate's bounded observation. The release owner must explicitly record that selection remains
eligible: a relevant security, admission, source, package, schema, config, design or contract change,
withdrawn approval, selected replacement, changed source/epoch/grants, stale evidence or changed
served identity withdraws the affected claim and requires new proof. Old observations remain history;
no receipt migrates to another candidate. #4749 retains its separate exact-current-main rule.

Exactly one bounded record is implemented: `devui_first_read_observation.v1`, owned by the existing
pure producer/validator in `app/ops/devui_vm102_runtime_receipts.py`. It consumes redacted operator
source packets and the existing inventory/activation validators; it does no host/network action or
persistence. Its closed schema records the candidate and source bindings above, preserved full
inventory gaps, source-preparation transaction/readback refs, independent browser and live journey
artifact manifests/digests, prerequisite observation times, zero-effect checks, owner acknowledgement,
and explicit `pass|refused` plus reasons. Host/source/installed/read observations must be timezone-aware,
no more than 24 hours old, not future-dated, and ordered after their applicable prerequisites; a new
envelope timestamp cannot refresh old observations. Historical immutable attestation/browser
artifacts retain exact candidate/applicability checks, and historical rollback pins additionally need
fresh compatibility evidence. Owner acknowledgement is a result after the read, not admission to
start it or a trial/acceptance fact. No synthetic normal/review/blocked/completed states are required
or created for this one-Issue observation.

Its only consumers are (1) the managed runtime through a separately named bounded read in
`app/builderops/devui_receipts.py`, revalidating retained input and listener/source identity per GET,
and (2) the first-read operator/owner observation procedure reporting M1 evidence on #5399. Retain
inputs in the existing read-only receipt source; do not create another store or generalized receipt
router. The existing full-system provider remains independent and unavailable without its complete
chain. The new record may establish only “this candidate supported this source-backed, zero-effect
read journey at this time.” It cannot feed full qualification/deploy/health/rollback producers,
`Ready to try`, #4749's pilot ledger, #5181 closure, M2 approval/effects, #4741/#5399 acceptance,
second-consumer proof or Kanban retirement. A summary/link on a parent is evidence, never acceptance.

Missing/malformed/secret-bearing packets, partial file replacement, stale/revoked sources, mismatched
candidate/origin/assets/documents, unproven TaskRecord lineage, rate-limited/incomplete required
reads, an inaccessible selected Issue or any observed write/refused boundary produce a typed
refusal and withdraw the first-read claim. Healthy independent evidence may remain visible with
its own provenance; no refusal is rendered as a successful empty view or complete-system health.

#### Minimum later first-read implementation

#5543 implements the three preceding stable anchors. Its closed production surface is the selected initial Issue importer in
`control_plane/client_cli.py` (reusing the existing gh reader, normalizer and authenticated client),
the bounded record kind/closed schema in `app/ops/devui_vm102_runtime_receipts.py` and
`config/platform/devui_first_read_observation.v1.schema.json`, and its distinct consumer in
`app/builderops/devui_receipts.py` wired through `app/builderops/devui_runtime.py`. Candidate packaging
in `Dockerfile.builderops`, `Dockerfile.builderops.dockerignore` and `requirements-builderops.txt`
retains that exact neutral dependency closure. The filtered build inputs include the
schema and the importer's existing `scripts/validate_issue_readiness.py` dependency used by the
reused normalizer. No new service, store, API route, visual
surface, profile engine or workflow executor belongs to the slice. Existing control-plane service,
store, auth/epoch and source grants are reused unchanged; a need to change those contracts requires
re-decomposition before coding, not expansion of this slice.

The CLI command is `task-import-issue --repository OWNER/REPO --scope issue:N --stack STACK
--issue N`, with the existing client connection and delivery-manifest arguments. Its output is a
client summary; source owners retain the independent authenticated exchange and fresh gh/API reads.
The pure producer accepts `--kind first-read` with `evidence` and `prerequisites`. Its ten closed
source packets are `selection`, `operator`, `source`, `github`, `task`, `exchange`, `installed`,
`browser`, `journey` and `owner`; prerequisites are the full `inventory` and `activation` records.
The exchange packet retains the exact UTF-8 HTTP `request_body`, its SHA-256, its decoded `request`
and observed `response`. The validator compares those bytes and decoded fields with preserved JSON types; it never
guesses a client's JSON serialization or reconstructs the response from a task row.
Nested evidence retains those type checks: epochs and the initial native envelope version are exact
integers; custody/probe/rollback references, stack and actor are nonblank strings; inspected documents
are a list of nonblank references. Native task timestamps must parse under the existing DevUI task
reader semantics. Hashing a packet does not validate its fields.
Every Source Docs entry, whether a plain path, backticked path or relative Markdown link, must
resolve to a candidate manifest document inspected during the journey; malformed entries refuse.
The closed schema fixes the output shape. The existing read-only receipt mount retains
`first-read/inputs.json` and `first-read/observation.json`. The separately named reader re-derives
that observation, fully validates the image-baked candidate inventory and content, binds the
retained Issue-required document subset to exact entries in that manifest, and checks live
Issue/task/epoch/grants on every admitted managed-read GET. The bounded receipt does not duplicate
the full candidate document manifest. Diagnostic `/healthz` and `/version` responses do not consult
observation sources or assert a first-read observation. Missing evidence leaves the initial journey accessible and its observation
refused. Owner acknowledgement and retention follow that journey.

The governing Issue names concrete behavioral `Verify:` tests. Its finite test surfaces are
`tests/builderops/control_plane/test_client_cli.py` and `test_api_clients.py` for real-source
normalization → authenticated initial transaction → addressed TaskRecord readback and replay/refusal;
`tests/builderops/control_plane/test_postgres_transaction_kernel.py` for the existing production
transaction/lease/no-outbox invariants; `tests/ops/test_devui_vm102_runtime_receipts.py` for exact
closed evidence, freshness, identity and rejection by every full-chain kind;
`tests/builderops/test_devui_receipts.py` and `test_devui_runtime.py` for retained-input rereads,
source withdrawal, admission and unchanged full-system/ready-to-try behavior; and
`tests/companion_ui/test_devui_managed_journeys.py` for the real standalone GET journey, exact
candidate and zero effects. Dependency packaging proof must exercise importer imports and schema
loading through the actual filtered Builder image input, not a Product-rich test environment.
Reuse these suites; don't replace them with a new harness.

Repository implementation can merge without live credentials, a deployment, full #5181/#4749 or M2.
It does not produce live evidence. Subsequent source-owner preparation and operator qualification/
release observations must use their existing authority, followed by the actual owner walkthrough and
bounded record. A missing live prerequisite blocks that observation, not its own producer's pickup.
Full-system qualification/pilot and M4 acceptance continue separately. Repository implementation
collects no live evidence.

### Liveness, candidate and operational evidence

`load_configuration` checks image-baked source equality, nonzero image/config fingerprints,
absence of Product configuration and an existing readable receipt directory. An empty readable
directory permits process startup; missing/malformed local configuration refuses before binding.
Typed qualification/deploy/health files are checked at read time. Their absence withdraws
deployment readiness; `/healthz` still reports only `listener_alive: true` and
`complete_dev_system_health: false`. The dated #5181 report of a stopped DevUI is an operational
observation, not proof that missing typed files necessarily prevent this code from starting.

`/version` supplies `source_sha`, `image_digest`, `config_fingerprint` and
`component_id: devui_projection`. These are diagnostics to compare with independently attested
image/config and typed deploy/health evidence. They do not attest themselves. Before a managed
pilot, the served shell/asset identity, this diagnostic identity, exact final-main browser proof
and the independently observed deployment must all bind the same candidate `M`. A new SHA,
image, configuration or route/origin requires affected proof again; an older receipt remains history.

The [2026-09-12 #5181 activation receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5181#issuecomment-5647954880)
reports the dedicated BuilderOps control plane at `c7a4da3a80a1108b269bd8e88c4535a17499290a`.
It is bounded component evidence, not current-main DevUI, complete-system health or full API-only
client-authority cutover. Fresh live evidence still belongs to these producers:

| Missing or separately bounded evidence | Producing authority / next admissible boundary |
| --- | --- |
| Complete 12-component topology, prepared/deployed identities and read smoke | #5181 consumes every inventory row above. Resident components need their own source/image/config and lifecycle observations; external rows remain external and Product Runtime remains excluded. Component liveness cannot substitute for complete-system smoke. |
| SoI Evidence availability, identity, authentication and freshness | Product/Runtime SoI owner supplies redacted read-only provider evidence from the qualified Dev System access path; no Product service/data is moved onto the Builder engine. |
| Model service identity, access and degradation | Model Access Substrate / model-service owner supplies fresh provider evidence; a model adapter, configured endpoint or fixture response is not observed reachability. |
| Linux outage/recovery probe and private Discord | #4076's current selected TEST-channel target must first be qualified by Platform and Operations. Heimdal/#5506 owns provider/channel/webhook and the consuming host's native secret reference. Only its redacted `probe_installation.v1` and `heimdal_discord_alert_channel.v1` evidence proves installation/drill. The latest [#4076 readback](https://github.com/RasmusTho/agentic-pkm-mvp/issues/4076#issuecomment-5650928513) leaves target qualification, provider/binding and live drill absent. It does not authorize a Builder VM installation or turn Product `/api/health` into a DevUI health signal; any Builder-specific probe requirement needs its own admitted target/config under those same owners. |
| Deploy wrapper host authority | PR #5516 adds fixed forwarder unit/systemctl/restart-authority preflight before deployment mutation and preserves refresh after API recreation. PR #5513 adds the shared Discord adapter and value-free host-secret contract. Both are repository evidence only; neither supplies live host, secret, drill or DevUI acceptance evidence. |

No part of this reconciliation authorizes service activation, credentials, provider changes,
deployment, a drill or owner acceptance. Keep the real operator gates and exact source producer
gaps visible on #5181/#4076; never fabricate their observations with a repository receipt producer.

### Normative receipt dependency order

The separate owner-authorized [bounded manual DevUI component promotion](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#bounded-manual-devui-component-promotion)
from #6105 may install and browser-verify only `builderops-devui/devui`. Its
`devui_component_deployment.v1` operational record is not an input to any full-system receipt below,
does not supply source qualification or Ready to try, and never establishes owner pilot, trial or
acceptance. It retains the complete inventory and its unresolved gaps. This bounded install path
does not change the ordered complete-system chain.

Its explicit config-only source-epoch rebind uses a closed v2 plan and the same component effect
and receipt owner. Before/after observations run the existing consumer's GET-only source client;
the receipt distinguishes source binding from refused or unavailable task data. Neither those
observations nor a changed configuration fingerprint supplies a full-system prerequisite, source
qualification, task correction, or transferred owner acceptance. See
[Explicit source-epoch rebind](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#explicit-source-epoch-rebind).

The full-system successful-deployment path is ordered by evidence dependency, not merely by receipt
appearance. It remains unchanged by the target
[M1 first-read boundary](#m1-first-read-qualification-target): the complete inventory and existing
activation feed that bounded evidence path, while its `devui_first_read_observation.v1`
record is never an input to any step below. Full `qualification`, `deploy`, `health` and `rollback`
validators retain their closed receipt types and complete component requirements; missing providers
continue to block their claims. The first-read producer/consumer set is closed under
[First-read candidate and observation boundary](#first-read-candidate-and-observation-boundary).
Neither path's schema consistency substitutes for actual operator evidence or authorization:


1. `devsystem_vm102_component_inventory.v1` records the complete topology and every unresolved gap.
2. `builderops_vm_rebuild_activation.v1` and `devui_vm102_runtime_qualification.v1` each depend on
   that inventory. They may run in parallel, but both must pass before deployment.
3. `devsystem_vm102_deploy.v1` depends on both qualification receipts and binds the exact candidate,
   migration result, configuration, inventory digest, and rollback-baseline state.
4. `devsystem_vm102_health.v1` depends on the completed deployment and binds post-deploy identity,
   readiness, ingress/auth, topology, and read-only smoke to that deployed candidate.
5. `devui-stage-a-read-only-owner-pilot.v1` depends on the health receipt plus #4748 exact-SHA
   browser evidence; it is not deployment or health proof.

`devsystem_vm102_rollback.v1` is a conditional side path after a deployment attempt, not a required
step in the successful-deployment path. It is admitted only when
`rollback_baseline_state: available` names a complete compatible identity and restored health/smoke
passes. `rollback_baseline_state: no_baseline` refuses rollback until a later successful deployment
establishes that runnable baseline.

| Receipt | Required proof | Does not prove by itself |
| --- | --- | --- |
| `devsystem_vm102_component_inventory.v1` | All inventory rows, placement class, owner, service/project, source/image, ingress/auth, health/version, deployment/lifecycle, migration/rollback fields, observed-at, and inventory digest; gaps are explicit | Residency or deployment |
| `builderops_vm_rebuild_activation.v1` | Fresh VM identity/ownership, rebuild activation, dedicated engine/project, migration/readiness, fencing, no dual writer, and redacted operator evidence | Complete Dev System topology or Dev UI deployment |
| `devui_vm102_runtime_qualification.v1` | Complete prepared component topology, exact engine/project/service and source/image/config identities, internal ingress/auth contract, explicit unobserved health/version, no-dual-writer contract and deployment/rollback ownership | Live host activation, residency, observed health/version, deployment or full-system readiness |
| `devsystem_vm102_deploy.v1` | Component-inventory digest, VM identity, exact candidate SHA, all image digests, pinned config fingerprint, owner, timestamp, migration classification/completion, and typed rollback-baseline state with a previous identity only when available | Post-deploy health, a runnable rollback target, or owner acceptance |
| `devsystem_vm102_health.v1` | Exact deployed identities, complete topology, health/version/readiness, internal ingress/auth, no-dual-writer proof, and read-only smoke results | Deployment authorization, promotion, or owner acceptance |
| `devui-stage-a-read-only-owner-pilot.v1` | Receipt-sourced URL/SHA, #4748 exact-SHA browser evidence, source-backed normal/review/blocked/completed projections, zero-effect journey, and owner acknowledgement | Any claim about components not covered by the pilot |
| `devsystem_vm102_rollback.v1` | An available previous known-good source/image/config identity, selected rollback identity, migration classification, restored health/version/read-only smoke, and preserved GitHub/BuilderOps authority | Reversal of a forward-only migration, authority data rewind, or rollback when no compatible baseline exists |

Required common fields are `receipt_type`, `receipt_version`, `target_vm` (`vmid: 102`,
`name: builder-system` as the logical system target), `observed_at`, `source_refs`,
`candidate_identity` when applicable,
`component_inventory_digest` when applicable, `evidence_fingerprint`, `secret_material: absent`,
and an explicit `gaps`/`refusals` list. The activation receipt must carry the inventory digest
and exactly one `receipt:devsystem_vm102_component_inventory.v1:<digest>` source reference;
its observation must be no more than 24 hours old and no more than five minutes in the future.
A receipt without the required evidence or with secret material is invalid. A live guest check
without the named receipt remains only an observation.

The normative `builderops_vm_rebuild_activation.v1` schema is closed at
[`config/platform/builderops_vm_rebuild_activation.v1.schema.json`](../../config/platform/builderops_vm_rebuild_activation.v1.schema.json)
and its pure producer/validator is
[`app/ops/builderops_vm_rebuild_activation.py`](../../app/ops/builderops_vm_rebuild_activation.py).
The producer consumes only a redacted operator evidence bundle; it performs no SSH, Proxmox,
Docker, Vault, or network access. A successful receipt binds the prerequisite inventory digest,
the VM identity, immutable candidate, dedicated engine/project, migration and epoch, post-reboot
service fencing, no-dual-writer quarantine, private authenticated ingress, and readiness.
`existing_runtime_reconciled` is an explicit activation mode for a bounded single-writer repair;
it does not claim that the current PR was deployed or that DevUI owner acceptance occurred.

The deploy preflight refusal envelope is a separate contract,
`builderops_vm_rebuild_activation_refusal.v1`, defined at
[`config/platform/builderops_vm_rebuild_activation_refusal.v1.schema.json`](../../config/platform/builderops_vm_rebuild_activation_refusal.v1.schema.json).
It is non-activating evidence (`activation_verdict: refused`, `mutation_performed: false`) and
must never be consumed as a successful activation receipt.

### Standalone DevUI receipt production

The repository-side producers for `devui_vm102_runtime_qualification.v1`,
`devsystem_vm102_deploy.v1`, and `devsystem_vm102_health.v1` are
[`app/ops/devui_vm102_runtime_receipts.py`](../../app/ops/devui_vm102_runtime_receipts.py),
with separate closed schemas under `config/platform/` bearing those exact names.
The Builder image includes the three schemas plus inventory/activation schemas and pinned
`jsonschema`; the producer can run in that neutral dependency closure without Product packages.
They consume redacted caller-supplied evidence and validated prerequisite receipts; they perform
no SSH, Docker, Proxmox, service activation, network request, or receipt persistence. The operator
retains responsibility for authentic evidence collection and storage in the existing BuilderOps
receipt source. Schema validation and a fingerprint prove consistency, not that observations
actually occurred or that deployment was authorized.

The CLI takes `--kind qualification|deploy|health --bundle <file.json>`. The bundle contains exactly
`evidence` and `prerequisites`; `--verify` instead takes exactly `receipt` and `prerequisites` and
revalidates the complete dependency chain. Evidence is explicit, and identical evidence produces
identical canonical JSON and SHA-256 fingerprints. Invalid input exits nonzero with a value-free
refusal and `mutation_performed: false`; it never prints the offending evidence. No receipt file,
ledger, cache, or authority store is created by the CLI.

Qualification consumes the complete inventory; deployment additionally consumes the existing
activation receipt and qualification, while health also consumes deployment. Observations must be
timezone-aware, at most 24 hours old, not future-dated, and ordered after their prerequisites.
Resident deploy observations must follow qualification and activation; all nonexcluded health
observations must follow the bound deployment. A newly stamped envelope cannot refresh old checks.
Canonical whole-receipt digests link qualification to deploy and deploy to health, matching the B1
reader. The inventory reference retains its existing component-inventory digest convention.
Candidate identity includes the control-plane and PostgreSQL pins plus the DevUI image and
configuration fingerprint. DevUI uses the same immutable Builder image; its managed configuration
has a separate fingerprint. Deployment rechecks the activation candidate, dedicated engine and
the control-plane topology's exact project against the activation's dedicated-engine project;
later receipts must retain the exact candidate, runtime and stable component identities.
The fixed `builderops-control-plane` project also applies to prepared and retained baseline evidence.
Qualification uses resident state `prepared`, deploy uses `deployed`, and health uses `healthy`.
External dependencies remain `external` and Product Runtime remains `excluded`. Health/version
is `not_observed` before health, `verified` in health, and `excluded` for Product Runtime.

All twelve inventory components remain present. `prerequisites.component_evidence` contains a
map for each receipt kind, keyed by component ID. Each source packet contains exactly its topology
row without `evidence_digest` or `source_identity_digest`; the validator compares its contents,
recomputes both digests and checks observation freshness. Resident source identities name a SHA,
image digest and config fingerprint; external identities name a source reference and version digest;
Product identity is null. The DevUI identity must equal the candidate's DevUI pins. The producer
computes `operator_evidence_digest` over canonical input evidence; arbitrary digest placeholders
cannot replace source packets. A new observation changes its digest without changing the stable
candidate or ownership contract. The operator retains original source packets with the receipt.

The standalone listener requires `devui-runtime-prerequisites.json` in the same read-only receipt
directory. Its contents are the retained producer input's `prerequisites` mapping: inventory,
activation, qualification, deploy, all three component-evidence maps, and rollback-baseline
evidence when applicable. This is the existing verification input, not another receipt or ledger.
Before normalizing the selected three receipts, the listener invokes the owner validator on each
against that input, then checks the selected chain and its own candidate pins. Missing, malformed,
stale or inconsistent prerequisites withdraw deployment readiness. Files are reread on each request;
partial operator updates fail closed until a consistent complete chain is present.

A positive health receipt requires observed source-owned health/version and all complete-system
read-only smoke checks. Missing providers cannot become successful full-system evidence through
the listener's liveness probe. Preparation and deploy receipts do not substitute for that gate.
First deployment retains `no_baseline`, null previous identity, no baseline references and exactly
`no_compatible_baseline`. An available baseline requires `prerequisites.rollback_baseline` with
prior `deploy` and `health` receipts plus `compatibility: verified_no_data_rewind`. Both prior
receipts must pass the same receipt-local stage, identity, digest, boundary and observation-time
invariants as current receipts, have valid closed shapes and fingerprints, the same previous candidate and compatible
runtime/placement, ordered timestamps, and a health reference to that deployment. Their digests are
bound in `rollback_baseline_refs` and `source_refs`. Historical known-good evidence has no current
freshness requirement; original dependency bundles remain in operator custody and current
compatibility must be explicitly rechecked. This is not a recursive history store. Neither baseline
state authorizes rollback, data rewind, or an operator action.

The standalone listener's local configuration preflight is deliberately narrower than a live
`devui_vm102_runtime_qualification.v1`: it establishes only that its explicit inputs can be read
without Product boot. Its successful startup, a fixture-backed test, and its `/healthz` response
must never be retained as complete VM102 qualification, deployment, health, or owner acceptance.
The later #5181 operational chain and #4749 pilot remain separate gates.

The deploy preflight also compares the configured BuilderOps and Product engine project listings.
If `builderops-control-plane` is present on both engines, it refuses with a duplicate-writer result
before image pull, database/service activation, readiness probing, or Tailscale configuration. The
preflight does not choose or stop either stack; an operator must make that bounded decision and
record the resulting single-writer evidence in `builderops_vm_rebuild_activation.v1`.

The VM 102 deployment host must run `gh attestation verify` locally immediately before deployment.
A separate runner's exit result cannot be handed off to deployment; no prior remote verifier result
is accepted. Before invoking it, the wrapper requires the fixed `builderops` context to resolve to
the existing local `unix:///run/docker-builderops.sock` endpoint. This execution-boundary check
does not qualify VM identity or deployment readiness; those remain separate receipt gates. The
validated runner baseline is GitHub CLI `2.83.2` with `gh attestation`; the
deployment host records its observed version and command exit without recording credentials. The
exact command and fail-closed boundary are defined in [Independent Authenticated Deployment ::
Approved candidate attestation runner](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#approved-candidate-attestation-runner).
A verifier exit of `0` proves only the candidate source/image attestation; it does not prove VM
identity, qualification, writer selection, migration, readiness, or deployment.

Where a receipt carries host identity, it must separately bind `proxmox_node: tars`,
`proxmox_vm_name: bob-1`, VM ID `102`, and `guest_hostname: builder-system`; `builder-system` must
not be substituted for the Proxmox VM name. The attestation prerequisite may run on Bob-1/guest
`builder-system` or a named access-controlled operator runner. The runner records its observed
version and command exit without recording credentials. The exact command and fail-closed boundary
are defined in [Independent Authenticated Deployment :: Approved candidate attestation
runner](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#approved-candidate-attestation-runner).

The inventory-only boundary is executable through the
[`devsystem_vm102_component_inventory.v1` schema](../../config/platform/devsystem_vm102_component_inventory.v1.schema.json)
and its [pure producer/validator](../../app/ops/devsystem_vm102_component_inventory.py). The
`python -m app.ops.devsystem_vm102_component_inventory --evidence <operator-supplied.json>` entrypoint
uses caller-supplied JSON only; it performs no host inspection and cannot emit residency,
qualification, activation, deployment, health, or rollback proof.
Its component evidence, owner, gap, refusal, and clear-text source-reference fields use
schema-closed non-claim values rather than free-form prose; additional operator or receipt evidence
is digest-referenced, so a gap cannot carry a credential or contradict the required refusals.

`devsystem_vm102_deploy.v1` has an explicit rollback-baseline state:

- `rollback_baseline_state: available` requires a complete, compatible, runnable previous
  source/image/configuration identity.
- `rollback_baseline_state: no_baseline` is the only valid first-deployment state. Previous identity
  fields are absent or null, `refusals` includes `no_compatible_baseline`, and rollback is refused.

Committed all-zero source, image, or configuration placeholders are invalid rollback identities;
they are bootstrap sentinels, not releases. Rollback remains refused until a later successful
deployment establishes a runnable baseline. The existing lower-level deploy-script receipt is
implementation evidence only and is not `devsystem_vm102_deploy.v1`; deployment and health
receipts remain separate typed contracts. The activation producer above is the implemented
boundary for `builderops_vm_rebuild_activation.v1`.

BCP-03 is implemented in the development baseline by #3789/PR #3929
(`app/builderops/control_plane/legacy_migration.py`): producer-derived expected-source
inventory across enumerated hosts/worktrees/mounts/automation/vault roots with real
resolver semantics and env-override consultation, host/user/freshness/manifest-hash-bound
acknowledgement, read-only hash-verified (pre- and post-read) adapters for the BuilderOps
SQLite store (including co-resident CKM/CEG tables), dispatcher SQLite/JSONL, epic-run
JSON, and file-first model inquiries, deterministic restart-safe import into a
domain-neutral authority sink under a new epoch with evidence quarantine,
duplicate-preventing tombstones, and expired-lease evidence, plus the
preflight/dry-run/import/reconciliation receipts BCP-06 consumes. This is the migration
mechanism only: no production cutover, writer disablement, or PostgreSQL adapter wiring
(BCP-06 owns the freeze window and the sink adapter), and remote-host env snapshots are a
recorded preflight limitation.

BCP-04 (#3791) adds the versioned authenticated control-plane client
(`app/builderops/control_plane/client.py`), its API-only CLI
(`python -m app.builderops.control_plane`) and `scripts/builderops_api_client.sh`
wrapper, delivery-manifest `(RepoRef, stack, task-class)` routing, the
client-facing service routes (records, inquiries, tasks claim/heartbeat/complete,
attempts, promotions, receipts, status, and the executor outbox claim), repo and
executor scope enforcement, typed fail-closed transport/auth/scope/conflict/
stale-lease errors with idempotent retry, and the control-plane store-boundary
and governance gates. This is not a production cutover either: the client targets
whatever service/store backend is configured and ships non-authoritative; the
legacy direct-SQLite `app.dispatcher`/`app.builderops` CLIs remain in place, and
BCP-06 owns activating production authority and freezing those legacy writers.
Issue #3968 closes the BCP-04 review residuals: all mutation paths now require
delivery-manifest routing before dispatch, reject stale cached/prior-route
reuse by reloading the addressed manifest per invocation, and promotion updates
can carry the store-required fenced lease through the client CLI. This remains
client-side request formation only; temporal protected-base manifest freshness
stays with BCP-05, and BCP-06 cutover authority is unchanged.

Issue #4898 adds the nullable, dormant row-derived post-effect recovery substrate. Its post-effect
claim and LSN identity are derived only from the locked outbox row; the API accepts only a row
locator, minimum fence, and closed readback outcome. This is mechanism support only: consumers,
production authority activation, and legacy `finish_effect`/self-closure behavior remain unchanged
and are not claimed as delivered here.

## TARS qualification contract

The repository-side candidate evaluator is `tars_host_qualification.v1`, with policy version
`tars-builder-system-baseline.v1`. This is the canonical BuilderOps owner contract for that evaluator;
the Platform and Operations specification remains the separate owner of host/platform boundaries.
It does not qualify a live host, authorize host or Proxmox mutation, or change Product/Runtime,
deployment, credential, network, or firewall authority.

The fixed Bob-1 BuilderOps isolation baseline is: VM ID `102`, Proxmox VM name `bob-1`, guest/system
hostname `builder-system`, two cores,
4096 MiB memory, 60 GiB disk, `vmbr0`, VLAN tag `42`, and network scope `guest-vlan-42`. The
candidate evaluator requires two non-empty distinct engine identities: a BuilderOps engine
identifier and a supplied Product engine identifier that do not equal each other. It also requires
no `pkm-*` Product Compose project and no production credential, vault, or network-identity
references on Bob-1 (VM ID `102`).

Candidate evidence is accepted only when it is no more than 24 hours old and fingerprint-verifiable.
The evaluator redacts recognized secret-key and secret-value patterns, and refuses recognized
credential-bearing evidence, including recognized opaque credential patterns. This is a
recognized-pattern check and does not claim universal raw-secret inference. A passing candidate
result is still not live qualification: `live_qualified` remains `false` until a separate governed
live-operations receipt exists.

GPU passthrough and test Tailscale are deliberately not qualification prerequisites. Repository
fixtures and candidate-policy tests are evidence of evaluator behavior only; they cannot establish
the live TARS state.

## Target boundary

- Bob-1 hosts the independently deployed BuilderOps API, PostgreSQL store, migration gate, outbox
  worker, and the other resident Dev System components only after the complete topology and
  qualification receipts pass.
- MacBook workflows call the authenticated API over an approved private path; no workflow opens
  PostgreSQL, shells into a database-owning CLI, or creates local authority.
- a privileged Builder System executor, wherever its separately evidenced execution adapter runs,
  calls the same API and alone holds any scoped GitHub/model credentials for
  review/repair/verification/merge orchestration;
- Product Runtime has no BuilderOps route, startup hook, state mount, credential, health path, or
  deployment ownership; and
- SQLite/JSONL/JSON remains only read-only migration input or an explicitly injected test adapter.

The existing authenticated service also owns the target finite
[bounded action admission](../BUILDER_FACTORY_ACCEPTANCE/README.md#bounded-action-admission) seam.
That owner contract specifies the immutable approval manifest, per-operation permissions,
destination reservation and finite recovery/readback rules. It does not add a service or queue,
activate the API authority epoch, or make a read-only DevUI endpoint an action boundary.

For the first `start_model_inquiry` operation, `service.py::commit_inquiry` at `POST /v1/inquiries`
currently calls `store.commit_record`; its `ModelInquiry` receipt proves record storage only. The
actual sanctioned launcher remains the fixed host-local `yggdrasil-model-inquiry` invocation owned
by [Start Model Inquiry](../../.codex/skills/start-model-inquiry/SKILL.md). Its existing
`ModelInquiryService` artifacts and `ModelInquiryRunner` terminal report produce inquiry evidence.
The admission adapter must delegate to that boundary and must not copy host proof, subscription,
lock, staging, provider or cleanup logic into this service.

FCP-04 / #4697 implements the repository inquiry approval/handoff, destination-owned
operation-key reservation and authenticated lookup/restart reconciliation. Live host activation
remains separate. Record-write idempotency and the fixed staging lock alone do not establish
launch deduplication. Inquiry stop is currently unsupported;
storing a record, observing a workflow terminal receipt and observing a requested process
termination are distinct facts. No fallback to browser state or a parallel local authority is
admitted by this contract.

#4169 retains the DDO-specific request/preview compiler, `DeliveryInitiation.v2`, reducer handoff,
typed lifecycle commands and CKM receipt projection. Its service command/journal admission does not
directly launch a worker; the existing DDO reducer and BuilderOps outbox/effect owners remain
responsible for execution. A separately approved Issue workflow must establish its own exact
permissions, destination/readback and existing executor fences before admission. An inquiry
approval grants no Issue, code, GitHub, merge, closure or deployment effect.

The [first approved Issue-delivery operation](../BUILDER_FACTORY_ACCEPTANCE/README.md#first-approved-issue-delivery-operation)
now defines the finite M2 extension under FCA-08. Its
[admission/readback responsibilities](../BUILDER_FACTORY_ACCEPTANCE/README.md#issue-delivery-admission-and-readback)
stay with this authenticated service, `CredentialRegistry` and the existing PostgreSQL
record/transaction/receipt/outbox owner. The #5551 repository-only FCA-ID-B candidate reuses
`dispatch_sessions` → `dispatch_issue_sessions` → `CodexIssueSessionLauncher`; its detailed
contract is the approved operation above. It supplies authenticated reservation, attempt and entry
observations, replay, and protected-effect integration through that same service authority. No
local epic run-state file or dispatcher lease becomes an approval or execution ledger. The existing
launcher requests claim, edits, publication, governed merge and closure; it does not obtain owner
manifest or effect authority from worker text, and unsupported stop remains refused.

FCA-ID-A, delivered by #5550, supplies the repository-only Issue subtype with atomic immutable
approval/readback admission, exact operation-key binding, fresh permission/epoch/expiry checks and
separate destination read/execute grants. FCA-ID-B provides the repository-only
reservation/attempt/entry, replay and protected-effect boundary. #5552 supplies FCA-ID-C repository
readback through the existing native task API, bounded GitHub REST readers, exact host-effect
receipts and DevUI projection; missing or contradictory evidence withdraws the claim. Host
activation, deployment, credential provisioning, one real delivery, candidate trial and owner
outcome remain pending in the [three source-anchored slices](../BUILDER_FACTORY_ACCEPTANCE/README.md#issue-delivery-implementation-slices).
The existing GitHub readers and closure owners supply PR/head/CI/review/merge/closure evidence;
authenticated worker text and process exit supply no delivery verdict. FCA-09 separately owns
candidate/profile-bound human trial/acceptance. This contract publication neither activates the
service/destination nor admits a new credential, candidate source, host or owner outcome.

## Implementation tasks

| # | Task | ID | Issue | Delivers | Depends on |
|---|---|---|---|---|---|
| 1 | [PostgreSQL Transaction Kernel](POSTGRES_TRANSACTION_KERNEL.md) | BCP-01 | #3792 | Store port, PostgreSQL schema/migrations, fenced leases, atomic idempotency + state + receipt + outbox | — |
| 2 | [Independent Authenticated Deployment](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md) | BCP-02 | #3790 / #5056 | Separate service app/Compose project outside the `pkm-*` failure domain, auth, release pin, rebuildable durability, health + alerting, trust boundary | BCP-01 |
| 3 | [Legacy Authority Migration](LEGACY_AUTHORITY_MIGRATION.md) | BCP-03 | #3789 | Complete SQLite/JSONL/JSON inventory, read-only import, evidence-quarantine/authority-tombstone report, authority epoch | BCP-01 |
| 4 | [API-Only Client Cutover](API_ONLY_CLIENT_CUTOVER.md) | BCP-04 | #3791 | MacBook skills/CLI/automation use authenticated API and fail closed with no local/direct-DB fallback | BCP-02 |
| 5 | [Demerzel Review And Merge Orchestration](DEMERZEL_REVIEW_MERGE_ORCHESTRATION.md) | BCP-05 | existing #3603; baseline PR #3620 merged | Migrate the delivered executor to API/PostgreSQL/outbox and scoped merge authority | BCP-02, BCP-04 |
| 6 | [Authority Cutover And Product Separation](AUTHORITY_CUTOVER_PRODUCT_SEPARATION.md) | BCP-06 | #3793 | Import/cutover, disable legacy writers, remove Product routes/startup, prove rebuild/no-fallback, archive sources | BCP-03, BCP-04, BCP-05 |
| 7 | [Owner-Doc Enactment And Closure](OWNER_DOC_ENACTMENT_AND_CLOSURE.md) | BCP-07 | existing #3690 | Reconcile shipped Builder System/store/dispatcher/deployment/security/health docs and close parent | BCP-06 |

Execution order:

`BCP-01 -> BCP-02`; `BCP-03` may start after BCP-01 and run beside BCP-02. Then
`BCP-02 -> BCP-04 -> BCP-05`; `BCP-03 + BCP-04 + BCP-05 -> BCP-06 -> BCP-07`.

Parent validation hub: #3788. BCP-01 is implemented in the development baseline by #3792/PR #3852,
BCP-02's repo/deployment contract is implemented by #3790 without live authority activation,
BCP-03 (#3789) is implemented in the development baseline by PR #3929 (mechanism only), and
BCP-04 (#3791) is implemented in the development baseline (client transport and gates only,
non-authoritative). The BCP-05 migration (#3603) follows BCP-04 acceptance, and BCP-06/07 remain
blocked.
BCP-05 and BCP-07 reuse existing issues rather than creating duplicate work. PR #3620 is the
merged BCP-05 implementation baseline; later migration lands in a new PR under the existing issue,
not by rewriting that merge. The BCP-05 filename and historical Demerzel label remain for traceability;
the current candidate runtime placement is the Bob-1/VM-ID-102 `builder-system` target, and no Demerzel
residency or activation is implied by the document name or the repository baseline.

## Post-effect merge readback

The #4897 API repair uses the existing nullable outbox columns and authenticated principal/fence
boundary. Authenticated status rereads the selected pin and successful deployment receipt from read-only
Compose mounts on every request; installed verification and phase producers use that fresh
projection automatically. Missing or changing files withdraw it. An explicit readback-file override
still must satisfy freshness and exact API identity. Outbox GET returns persisted post-effect phase, original pending anchors, reconciled
sequence/LSN, outcome and closed exact merge evidence. A recovery claim for `github.merge` retains
the original pending identity. Ordinary negative reads remain retryable; they cannot finalize a
merge effect. Exact governed positive readback may reconcile once, and replay rejects changed
evidence. Other effect types retain their existing compatible recovery contract.

Consumers require `post_effect_merge_readback.v1` plus a fresh exact independent deployment/pin
readback. The API's source/image diagnostics are checked against the attested deployment receipt,
selected image pair, schema and authority epoch. Missing or drifting evidence refuses activation.
This repository mechanism does not establish a deployed host or authorize credential provisioning;
[the independent deployment contract](INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md) owns rollout.

## Cross-task invariants / partial-failure safety

1. **One authority epoch.** At most one production PostgreSQL authority epoch accepts mutations.
   Legacy sources are frozen before import; no live SQLite lease is imported.
2. **API-only authority.** Every production client, including the Builder System executor, uses the
   authenticated API. Only the BuilderOps data layer reaches PostgreSQL.
3. **Atomic local transition.** Idempotency result, guarded state mutation, receipt, and outbox intent
   commit in one PostgreSQL transaction. If any part fails, none becomes visible. The local
   PostgreSQL commit is the acknowledgement gate for API success/replay, dependent authority
   transitions, and outbox claim eligibility. BuilderOps durability is rebuildable: no archive
   pipeline or recovery target is admitted, and a deferred backup capability cannot affect readiness.
4. **Durable, reconciled external effects.** After an eligible intent is claimed, the executor
   commits a fenced pre-effect attempt/receipt locally before calling GitHub; an uncommitted attempt
   leaves GitHub untouched (ADR-0062 A1). A timeout is `unknown`, not `failed`; retry reads GitHub
   before repeating, and terminal success requires GitHub readback bound to repo and current SHA.
   After a service rebuild, external effects reconcile against GitHub before the executor resumes.
5. **Fenced leases.** Stale workers cannot mutate after expiry/reassignment; fencing survives API,
   worker, and database restarts.
6. **Credential/policy non-transitivity and non-persistence.** A credential/lease for repo A cannot
   act on repo B. The privileged executor re-resolves the protected-base delivery manifest and a
   host-side `RepoRef` credential mapping; client-selected policy cannot weaken it. The GitHub effect
   is conditional on the same protected-base/manifest authorization fence or a merge queue that
   revalidates it, so a post-validation base/policy change produces no merge. Product and general
   clients cannot obtain merge credentials. Raw secrets never enter PostgreSQL, outbox payloads,
   receipts, artifacts, logs/metrics, or WAL. A future deferred backup capability requires a separate
   custody decision and cannot be inferred from this deployment contract.
7. **Independent lifecycle and failure domain.** Product start/stop/deploy/health cannot
   start, stop, publish, or rebuild BuilderOps, and BuilderOps failure does not change Product
   process ownership. The BuilderOps service/database run outside the `pkm-*` container-VM failure
   domain (ADR-0062 A2), and `/healthz` is wired into the operator alerting path. Degraded mode:
   with the control plane unreachable, repo-authorized direct git/GitHub work continues without
   fabricating BuilderOps state; orchestration-gated actions wait.
8. **No authority rewind.** Rollback selects a compatible prior code/config/image pin. After a
   rebuild, external effects reconcile against GitHub before writes reopen under current fencing;
   BuilderOps never rewinds surviving state or re-enables SQLite/JSONL/JSON.
9. **Artifact integrity.** Large artifacts may remain content-addressed files, but identity, state,
   terminal receipts, and promotion/outbox status are PostgreSQL-authoritative.
10. **Fail-loud cutover.** Incomplete producer-derived source coverage, an unenumerated host/
    worktree/container root, authority-bearing ambiguity that is neither evidence-resolved nor
    converted into a duplicate-preventing non-authoritative tombstone, failed rebuild preflight,
    unhealthy schema/outbox, missing credentials, or an extant Product route blocks cutover. Plain
    quarantine is permitted only for evidence-only material that cannot authorize or replay effects.

Partial-failure examples:

- If the API commits an outbox row and crashes before responding, an idempotent client retry creates
  no second intent and returns the original committed result.
- If the executor crashes between claiming an intent and committing its fenced pre-effect attempt,
  GitHub is untouched; on restart the same deterministic operation executes once.
- If GitHub accepts a merge/create request and the executor times out, the executor reconciles by
  deterministic marker/repo/SHA before retry and records the readback receipt.
- If import sees two authority-bearing records with one identity and different hashes, neither is
  chosen silently; cutover stays blocked until evidence resolves the conflict or a non-authoritative
  tombstone reserves every identity/operation key and makes replay fail closed.
- A deferred backup/restore proposal has no effect on BuilderOps deployment or cutover until it is
  separately governed and accepted.
- If BuilderOps is unavailable, MacBook commands return a typed unavailable/auth error. They do not
  initialize SQLite or fall back to direct GitHub lease simulation.

## Terminal task payload-status correction

Repository support from #6175 adds `POST /v1/tasks/{task_id}/correct-payload-status`,
`BuilderOpsControlPlaneClient.correct_task_payload_status` and the API-only CLI
`task-correct-payload-status`. This is a narrow metadata-maintenance operation: an already-completed,
repo-qualified GitHub Issue task with `payload.state=completed` and `payload.status=ready` may align
only its redundant payload status to completed. It accepts no arbitrary payload or state patch and
refuses Issue-delivery/continuation bindings. The ordinary claim/transition/complete guards are
unchanged; a generic lease does not authorize task lifecycle or effect writes.

The existing principal must have both addressed `tasks:write` and `leases:write` grants and an
unexpired generic maintenance lease on `payload-status-correction:<task_id>`. The service binds its
holder/actor to the authenticated principal, requires the full claimed lease with its repository
matching the request envelope, enforces repository scope and current authority epoch,
and retains existing durable-secret rejection. The closed request carries exact expected completed
state, positive integer version, timezone-aware update time, canonical before-payload SHA256,
reviewed proposal SHA256/reference and an idempotency key. Hashing uses compact sorted-key UTF-8
JSON with `ensure_ascii=False`; persisted JSONB contains no non-JSON numeric values. A proposal
reference is an audit binding, not server attestation of human approval or GitHub completion.
The operator separately verifies current GitHub completion/merge evidence and execution authority.

The store takes the existing recovery fence, idempotency lock, task advisory lock, generic lease
row lock, task lease row lock and task row lock in that order. Under those locks it rejects active
task ownership, stale/foreign maintenance fencing, state/version/time/hash or GitHub identity drift.
It changes only payload.status plus native version (+1), DB-clock update time and the authenticated
correction envelope. The historical source snapshot, every other payload value, expired task lease
and task fencing token remain intact. A `task.payload_status_corrected` receipt and the existing
idempotency result retain old/new versions, timestamps, payload hashes, previous/current envelopes
and proposal binding atomically. No lifecycle transition or outbox intent is created. No schema
migration or new ledger is introduced.

Success returns the actual receipt sequence and finalized local recovery LSN. After a lost response,
replay the exact request with the same key: the persisted result is recovered even if the maintenance
lease has since expired/released, without a second correction. A different request under that key
refuses. A caller must not manufacture a new key after an unknown result. The source owner retains
the authenticated exchange, then independently reads task/status and production DevUI source and
browser results. Existing task GET does not expose correction transaction evidence. Release the
exact generic maintenance lease through `POST /v1/leases/release`,
`BuilderOpsControlPlaneClient.release_lease` or API-only `lease-release` after verified completion; failed or
unknown cleanup is reconciled through that same lease identity and idempotency key. The cleanup
route requires existing `leases:write`, current epoch, matching repository/holder and generic kind;
it delegates fencing and durable replay to the existing store and cannot release task ownership. Do not roll the task back to ready
or rewind a version to compensate for an observation failure.

Repository implementation and tests do not install this support or apply the task5495 correction
on VM102. Exact control-plane candidate promotion/rollback, existing writer-grant qualification,
fresh execution-bound proposal and live apply authority belong to #5181 and remain separate.
Current-source admission, useful task data, owner acceptance and complete system/source
qualification are distinct gates. This operation does not refresh a historical `sync_state`,
transfer owner acceptance to another config, or establish complete qualification.

## Capability acceptance criteria

- [ ] One authenticated API endpoint on Bob-1 (VM ID `102`) coordinates records, tasks, leases, attempts,
  idempotency, receipts, and outbox state against one PostgreSQL authority.
  Verify: BCP-01/02 contract tests named in their task files.
- [ ] Every authority-bearing record carries the mandatory multi-repo envelope; leases,
  idempotency, promotions, and routing are namespaced by repo and fail closed on absent/ambiguous
  `(repo, stack, task-class)` policy.
  Verify: BCP-01 multi-repo namespace test plus BCP-04 delivery-manifest routing test.
- [ ] A MacBook client and the privileged Builder System executor can complete a restart-safe task flow
  without direct database access or local-authority fallback.
  Verify: `tests/builderops/control_plane/test_end_to_end_api_flow.py::test_remote_client_and_executor_share_one_authority_epoch`.
- [ ] A crash at each state/outbox/external-effect boundary produces no duplicate accepted transition
  and a reconcilable receipt chain.
  Verify: `tests/builderops/control_plane/test_outbox_recovery.py::test_external_effect_crash_windows_reconcile_once`.
- [ ] A producer-derived manifest proves the complete client/Bob-1 VM-ID-102 worktree/container source
  universe, and every expected source is imported, quarantined, tombstoned, explicitly accounted
  missing, or archived, with no live lease carried into the new epoch. Evidence-backed repo
  provenance is backfilled. Plain quarantine contains only evidence-only material; every authority-
  bearing ambiguity is evidence-resolved or represented by a duplicate-preventing,
  non-authoritative tombstone before activation.
  Verify: BCP-03 migration reconciliation receipt plus BCP-06 cutover receipt.
- [ ] Product Runtime contains no BuilderOps route, process bootstrap, data mount, secret, or health
  dependency, and its lifecycle remains healthy with BuilderOps stopped.
  Verify: `tests/architecture/test_builderops_product_separation.py::test_product_runtime_has_no_builderops_ownership`.
- [ ] A rebuild from repository source, attested images, configuration, and VM-local secret references
  reaches migration-gated readiness without a backup, restore, recovery target, or WAL archive.
  Verify: `tests/ops/test_builderops_deploy_contract.py::test_deploy_and_rollback_receipts_bind_pin_schema_and_epoch`.
- [ ] Durable state contains no raw client/database/GitHub/model credential, and rollback/rebuild
  cannot rewind surviving state.
  Verify: `tests/ops/test_builderops_deploy_contract.py::test_readiness_failure_reactivates_previous_live_release`.
- [ ] A verification-gated merge uses the repo-scoped executor credential, independently binds the
  protected-base delivery manifest and host credential mapping to the current PR SHA, executes only
  through a GitHub-enforced base/manifest conditional or revalidated merge queue, rejects a base or
  policy change after final validation, and becomes terminal only after GitHub readback.
  Verify: the migrated #3603/#3620 test baseline, BCP-05 protected-base race test, and runtime receipt.

## Backlog reconciliation

- **Reuse #3603 and the merged PR #3620 baseline** for BCP-05. Preserve the delivered
  review/repair/recovery logic; replace its dispatcher-SQLite ledger and direct claim boundary with
  the BuilderOps API/PostgreSQL contract in later migration work. Do not reopen or rewrite #3620.
- **Reuse #3690** for BCP-07. Its old host-stable-SQLite wording is superseded and must be updated
  when the BCP-06 cutover is proved.
- **Supersede the target of #3686 / PR #3695.** Their fragmentation and host-ack evidence is required
  by BCP-03; host-stable SQLite is not a production destination.
- **Do not duplicate #3174.** Repo-explicit skill targeting and cross-repo promotion-copy work remains
  there; BCP-04 consumes its contract where delivered.
- **Preserve #3288 model inquiry behavior.** BCP-03/06 migrates its file-only authoritative envelope
  and receipts while retaining immutable content-addressed artifacts.
- **Preserve #3224** as the existing autonomous review/repair/closure validation hub.

## Validation and owner-doc promotion

Each child posts its verification receipt to the parent validation hub. BCP-06 performs the one-way
authority cutover only after BCP-01 through BCP-05 are accepted. BCP-07 updates current-state owner
docs only after the deployed topology proves the claims; this specification must not make future
behavior read as shipped.

## Related docs

- `docs/adr/ADR-0010-builderops-vault-authority-boundary.md`
- `docs/adr/ADR-0062-builderops-ecosystem-wide-enabling-system.md`
- `docs/audits/BUILDEROPS_CONTROL_PLANE_2026-07-15.md`
- `docs/architecture/SBS_OPERATING_MODEL.md §3`
- `docs/development/BUILDER_SYSTEM_PROCESS_MAP.md`
- `docs/AGENT_ISSUE_DISPATCHER.md`
- `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`
