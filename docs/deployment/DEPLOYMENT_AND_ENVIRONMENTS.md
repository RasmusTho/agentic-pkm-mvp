# Deployment and Environments

State: Canonical deployment source-of-truth for the `dev` / `test` / `prod` channels. Defines how images are built once and promoted, how the API stacks and Companion UI gateways are deployed as managed units, the deploy / rollback / migration-gate / health-gate procedure, and the auth↔topology decision behind the docker bridge.
Doc role: Core SoT (deployment)
Authority: Canonical deployment + environment-separation contract. `docs/ENVIRONMENTS.md` owns environment *selection* and *path scoping* (what data/config each channel touches); `docs/RELEASE_CHANNELS/README.md` owns *channel identity, per-channel DB isolation, promotion-plan contract, migration reversibility classification, and rollback semantics*. `docs/YGGDRASIL_PLATFORM_AND_OPERATIONS_SYSTEM/README.md` owns the target ecosystem boundary for the operational platform; it does not replace this current deployment contract. This document owns *how a deploy physically happens*: image build/promote, managed gateways, deploy/rollback runbook, health gates, and the proxy-trust topology. Operations, runbooks, and component docs should reference this document instead of restating deployment procedure.
Temporal class: operational
Review cadence: as deployment topology, build pipeline, or channel ports change
Infrastructure reference review: 2026-10-21 (status ownership and stale October 3 paragraph only)
Last reviewed: 2026-10-26 (#6342 BWS recovery transaction, repository-only; no new live host or service verification)
Last live runtime verification: 2026-10-11 UTC (accepted native DEV/TEST activation, health/version/UI and isolated PostgreSQL verification under #5675; the earlier read-only route checks remain separate, and `prod` was not queried)
Last verified against: `docker-compose.yaml`, `docker-compose.{dev,test,prod}.yml`, `docker-compose.{full-host-vault,legacy-vault,test-vault}.yml`, `Makefile`, `Dockerfile`, `scripts/lib/companion_ui_startup.sh`, `scripts/lib/instance_ownership_host_state.sh`, `companion-ui/companion-app/companion_ui/workspace/serve_dev_page.py`, `serve_production_page.py`, `app/auth.py`, `app/version.py`, `app/api/routes/health_contract.py`, `app/activation/ask_synthesis.py`, `config/platform/product_tars_channel_topology.v1.schema.json`, `app/ops/product_tars_channel_topology.py`, `docs/deployment/profiles/TARS_PROXMOX.md`; owner clarification for the TARS → Bob-1 / builder-system identity mapping is recorded in BuilderOps LearningSignal `lrn_20260910211500_ab12b37b`; Builder Vault dated evidence is recorded in `docs/handoffs/TARS_CHANNEL_ACCESS_MEMORY.md`, `docs/handoffs/TARS_CHANNEL_ACCESS_REPAIR_RECEIPT_2026-09-07.md`, and `docs/handoffs/TARS_DEV_WATCHER_UPGRADE_2026-09-07.md`; read-only live evidence is recorded in [MARR Issue #5618, 2026-10-03 addendum](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5618#issuecomment-5973820903); Issue #5868 and the existing-secret deployment Verify targets, which establish repository behavior only.
Verification update (2026-10-10): repository support includes post-merge image admission and private-host dev/test orchestration under #5922. Deterministic verification establishes the orchestration, digest and migration boundaries; live activation and functional channel acceptance are recorded separately under #5675.
Verification update (2026-10-11): the accepted full controller flow committed DEV and TEST at one immutable candidate from `main` at `216ef75e9a2ea009e547e96497a0bb2532b9a379`, each 547/547 selected PG tests, with the current shared profile, health/version/UI, matching native/stream envelopes and exact owned cleanup/lock readback. The [actual receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5675#issuecomment-6105991683) establishes the PG coverage handoff. Permanent controller installed/loaded source, runtime and checkpoint are recorded separately on #5675 after reviewed-main installation; native PG/smoke does not establish production eligibility.
Verification update (2026-09-29): BWS-03/#5679's encrypted reader-token push command was delivered by PR #5732 (merge commit `6b0ee40a721c65d7bb792c306eb11fc88e2a4cef`). At that point this established repository support only; see the 2026-10-15 #5667 update below for the later component-specific live receipts and the remaining integrated acceptance gate.
Verification update (2026-10-15): #5667 comments [#6114638077](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114638077) and [#6114724380](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114724380) verify the current Free-plan entitlement, both existing reader tokens' access to both projects, active encrypted reader services and matching receipts on ygg-dev, ygg-test, and ygg-prod, the exact MARR non-prod binding, and retirement of the unused generic helper/token. Comment [#6114787299](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114787299) accepts the Demerzel normal-writer model and same-user bearer residual. These component receipts do not establish the complete target/action-bound DEV/TEST/PROD deployment/runtime acceptance; #5667 remains open for that parent gate.
Verification update (2026-10-26): Issue #6342 adds repository support for one fresh, exact DEV/TEST BWS source-installation transaction. Its synthetic transaction tests do not establish live operation admission, host recovery, candidate admission, or same-image DEV/TEST acceptance; the owner gates under #3347 remain controlling.

## Why this document exists

Deployment follows the [RSC-01 continuity classification](../REBUILDABLE_SYSTEM_CONTINUITY/README.md#rsc-01-continuity-classification): retained human artifacts, companions, and document-backed governance receipts remain continuity authority; machine mirrors and deployment projections are rebuildable; diagnostic dumps and optional backups are evidence/ergonomics only, never semantic authority or a mandatory restore proof. Deployment journals, leases, ownership records, and fences are operational safety state. Missing lineage requires a new inactive fenced bootstrap and owner-native/external readback before activation; this document does not claim shipped total-loss recovery.

## BuilderOps local rebuildable deployment contract

The BuilderOps control plane is a separate deployment boundary from the Product channels. Its API
binds only to loopback; authenticated private ingress is supplied separately and does not turn the
local port into a public endpoint. Its local PostgreSQL posture is explicitly rebuildable: archive
mode is disabled, the archive command is empty, and the Compose project declares no recovery-egress
network, WAL archive credential, recovery target, backup service, or recovery secret.

This posture is deliberately not a backup, point-in-time recovery, or restore claim. The local WAL
guard refuses archive drift, WAL growth above 2 GiB, and excessive data-volume use; PostgreSQL also
pins `max_slot_wal_keep_size` to 2 GiB. No backup/restore tooling is enabled by a local rebuildable
deployment; any future capability requires a separately governed contract.

The deployment wrapper preserves the previous source and image pins as rollback material and records
both current and previous immutable image identities. A rollback changes the selected release but
does not restore an older database snapshot. Setup-specific placement, qualification evidence, disk
headroom, and Linux alert installation belong in a deployment profile such as
`docs/deployment/profiles/TARS_PROXMOX.md`; they are not generic deployment facts.

## Complete Dev System placement and admission

The separately owner-authorized [bounded manual DevUI component promotion](../BUILDEROPS_CONTROL_PLANE/INDEPENDENT_AUTHENTICATED_DEPLOYMENT.md#bounded-manual-devui-component-promotion)
in #6105 installs only the existing read-only DevUI component through its fixed engine/project,
attestation, image/config, rollback and browser-smoke boundary. It never runs Product channel
promotion, control-plane migrations or source/credential provisioning, and its component record
cannot satisfy complete-system qualification or owner acceptance. The full-system contract below
is unchanged; a component installation is reported with its exact limits.

The portable deployment contract admits a selected setup profile; it does not choose a host. The
TARS/Proxmox profile selects TARS VM `bob-1` (VM ID `102`, formerly referred to as `vm102`) as the
intended cohesive runtime home for the complete Builder System / Dev System. The guest/system
hostname is `builder-system`: it is the system running on `bob-1`, not the Proxmox VM name. This
includes Dev UI as a read-only projection component and the BuilderOps control plane and its internal
providers. It is not a Dev UI-only deployment and it does not merge the Dev System with Product
Runtime.

This identity mapping is naming authority only. It does not claim live qualification, residency,
deployment, health, or SSH access; those facts still require the receipt-bound evidence below.

The complete topology and all unresolved components are owned by
[`docs/BUILDEROPS_CONTROL_PLANE/README.md :: Complete Dev System VM-102 topology contract`](../BUILDEROPS_CONTROL_PLANE/README.md).
Every component must be classified as `VM-102 resident (target)`, `explicit external dependency`,
or `intentionally non-runtime`, with an owner, service/project, source/image identity, ingress/auth
posture, health/version evidence, deployment role, lifecycle evidence, migration boundary, and
rollback boundary. An unknown or unavailable component remains an explicit gap and blocks complete-system admission;
it cannot be silently omitted or inferred from a guest check.

The separate [M1 first-read qualification target](../BUILDEROPS_CONTROL_PLANE/README.md#m1-first-read-qualification-target)
has the bounded #5543 qualification/observation implementation for one real Issue read; live
qualification remains unproven.
It preserves the complete inventory and applicable host/engine, naming, no-dual-writer, source-grant,
private-ingress, operator/Linux-probe, migration and rollback prerequisites. Its bounded record
can attest only the exact selected candidate's observed journey; it cannot authorize deployment,
substitute for any full receipt below, erase an unconsumed component gap, close #5181 or establish
#5399 platform acceptance. The [minimum later implementation](../BUILDEROPS_CONTROL_PLANE/README.md#minimum-later-first-read-implementation)
keeps repository producer/consumer verification separate from source preparation, operator release
and live owner observation. The bounded reader changes no full-system validator or operator permission.

### VM-102 deployment receipts

The ordered receipt schemas and first-deployment rollback refusal are owned only by the
[VM-102 evidence and receipt contract](../BUILDEROPS_CONTROL_PLANE/README.md#vm-102-evidence-and-receipt-contract).
This portable deployment document consumes that contract without redefining it. It still refuses a
screen observation, Project view, unbound guest readback, healthy default-engine stack,
secret-bearing evidence, or absent compatible rollback baseline as deployment or rollback proof.
The first inventory receipt is produced and validated only through the linked owner's
[`devsystem_vm102_component_inventory.v1` executable boundary](../BUILDEROPS_CONTROL_PLANE/README.md#vm-102-evidence-and-receipt-contract);
this deployment contract does not collect host evidence or duplicate its schema.

### Infrastructure-to-application interface (Issue #5856; preparation only)

A future private infrastructure repository may prepare the selected host and guest prerequisites,
but it does not become a second deployment owner. Its redaction-safe interface to this document is
limited to the selected guest identity, private endpoint or ingress reference, storage/network
attachment references, and prerequisite readiness. It must not publish secrets, private host
identifiers, database paths, vault paths, or a mutable application checkout.

The application side supplies an immutable image/source identity, selected channel configuration,
migration classification, and release/deployment receipt. Application artifacts and image builds,
Compose service topology, migrations, database/data and vault semantics, channel selection,
promotion, rollback, and runtime health remain owned by this deployment contract and their linked
Product/Runtime owners. A future normal sequence is infrastructure plan and approved effect → guest
prerequisite check → this document's deploy/migration/health gates; a plan or guest check cannot
authorize the next stage.

The finite pilot described in [the Platform and Operations owner](../YGGDRASIL_PLATFORM_AND_OPERATIONS_SYSTEM/README.md#proposed-separate-infrastructure-repository-and-disposable-pilot-issue-5856-preparation-only)
uses one disposable dev/test resource and proves provider import/plan, least-privilege scope,
protected state and guest checks. It does not qualify VM-102, admit the complete Dev System, select
a Product Runtime channel, or change the current deployment sequence. Host/VM qualification remains
[#5052](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5052), the BuilderOps control-plane
contract remains [#3788](https://github.com/RasmusTho/agentic-pkm-mvp/issues/3788), the startup
validation chain remains [#4913](https://github.com/RasmusTho/agentic-pkm-mvp/issues/4913), and
secret/provider qualification remains [#5667](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667).
Those issues retain their lifecycle owners; this preparation neither adopts their children nor
introduces a new complete-platform admission gate.

## Product Runtime channel placement

The intended Product Runtime placement for all three channels (`dev`, `test`, and `prod`) is the
TARS-hosted Linux VM topology selected by the TARS deployment profile. This is a placement contract,
not a live residency or deployment claim. The exact channel VM, Docker engine, source/image, ingress,
health/version, data, backup, and rollback identities must come from a fresh,
redaction-safe `product_tars_channel_topology.v1` qualification input; unknown values remain explicit
gaps and do not authorize a channel operation.

Demerzel/Mac mini is not the `dev`, `test`, or `prod` Product API host. It is also the designated
Codex CLI model executor for the Model Access Router, reached over the accepted VLAN-only mTLS path;
Tailscale is not a prerequisite for that route. Local Compose/Colima is an explicitly
non-authoritative development fallback. TARS VM `bob-1` (VM ID `102`) is the separate complete
Builder System / Dev System target, running guest/system `builder-system`, and must not be used as a
Product Runtime channel VM or engine. BuilderOps and Product Runtime placement therefore remain
separate authority boundaries.

Provider and model selection is resolved by capability configuration. Neither this placement profile
nor the topology qualification input encodes a provider, model, or Codex-only runtime architecture.

## Current infrastructure status

[yggdrasil-infra — Current local infrastructure](https://github.com/RasmusTho/yggdrasil-infra/blob/main/CURRENT_STATUS.md) owns the dated observed host, VM-role,
engine, network, storage and service inventory. Its 2026-10-21 read-only pass includes the three
Product guests and BOB-1's dedicated BuilderOps engine; it is not a deployment, qualification,
functional-acceptance or promotion receipt. Builder Vault holds the sanitized handoff and private
host-local evidence locator. The October 3 runtime paragraph formerly here is superseded as current
status, including its absent-worker and unknown-TEST-image claims.

This document retains the physical application deployment procedure, managed-unit topology,
migration and health gates. The dated successful native DEV/TEST flow recorded above remains
historical acceptance for its exact candidate; it does not establish today's channel health.
Infrastructure observations neither alter the remaining qualification/credential gates nor grant
production action. Local Compose projects remain fallback resources rather than evidence for the
Linux channel deployment.

### CI deployment automation posture

The repository builds and verifies SHA-identified application images. After a successful `main` push
build, `.github/workflows/postmerge-dev-test.yml` admits its exact source-run image proof with read-only
Actions permissions. The private macOS controller in `scripts/postmerge_dev_test.py` polls that same
proof and calls the existing native host boundary for `dev` then `test`, using one immutable digest.
The existing health, version, fleet-image and UI smoke gates plus the fixed isolated PG acceptance
profile must pass on dev before test starts. The exact dev operation must also pass fixed heavy
qualification (#6227); a red candidate is held while later builds proceed. Each stage runs its own
PG profile at the same digest.
Actions receives no deployment credentials; there is no extra human approval between ordinary stages.

`scripts/install_postmerge_controller.py` installs the host-local LaunchAgent from a clean,
reviewed-main tooling checkout. It archives the exact reviewed SHA into
`postmerge/tooling/<sha>/source` under the existing private controller state directory and creates a
separate `runtime` with copied Python executables. It copies the existing host SDK closure
(`bitwarden-sdk`, `python-dateutil`, `six`) at the exact versions owned by
`requirements-bws-deploy.txt` from the supplied qualified Python into the private pin. Distribution
versions and copied-file hashes are checked, with no package download or candidate dependency.
The supplied `--python` must expose those exact distributions in its isolated environment; missing,
wrong-version or incomplete packages refuse setup before LaunchAgent replacement. The LaunchAgent runs
that pin with `-I -S`; its stdlib startup wrapper checks the pinned interpreter identity and the real
controller/native/lazy receipt imports and the real unauthenticated SDK factory before polling. Native host children load that same source
explicitly, independent of candidate working directory or Python environment. A broken pin exits 78
and reports a failed startup heartbeat through the existing Actions-write liveness workflow. The
stdlib reporter reads the existing checkpoint sequence and time together under the existing lock;
its `after_sequence` frontier never allocates or changes activity, native operation IDs, pause or
last-green state. It floors the diagnostic time at that checkpoint time, preserving history
pagination safety after host-clock correction and delayed signal admission. Failure at frontier
`k` outranks activity through `k`; only a later actual activity supersedes it. A fresh DEV verdict
alone cannot clear the failure, and a later active pause stays red with its existing expiry rules.
The reader follows first-parent main history through diagnostic-only commits; only actual sequenced
activity supplies a pagination clock floor. This relies on the existing single-host authority and
ordinary append-only main progression. Missing, invalid or busy private state refuses reporting
without initializing it. The writer keeps its zero-future/two-hour admission window: a future or
stale report refuses, never lowers its saved time. Dispatch is asynchronous; `sent` records dispatch
acceptance, not successful status admission. State/clock/transport refusal remains observable through
the bounded startup log, failed signal workflow or scheduled missing/stale-heartbeat check. A failed new
installation preserves the existing LaunchAgent and checkpoint; select a fresh reviewed tooling SHA
for upgrades or recovery. An existing corrupt pin refuses reuse rather than being overwritten. Candidates never update the tooling pin. This is repository support
(#6225), with host activation still under #6170 and release acceptance under #3347. Install the updated
native VM runtime once through the existing deployment installer before enabling the poller. Future automatic candidates fetch their exact Git
objects from the public repository under the native channel lock, without moving the retained
checkout or passing credentials. A private atomic checkpoint deduplicates build attempts. Stable
candidate/channel operation IDs resume an interrupted call through the existing native journals,
including a terminal result written before the checkpoint; unknown outcomes are retried with that
same ID and never silently treated as completed. A pending checkpoint may be retired as
`superseded_before_deployment` only when a read-only, exact candidate/channel/operation-bound probe
proves that the operation ID never entered the append-only host admission history and that the native
channel has no matching journal, request, worker, or lock footprint. The probe crosses the host
boundary with fixed content-free fields only, then appends a durable same-ID retirement fence while
the host admission lock is still held; a crash before the local checkpoint write reuses that fence,
and the fenced ID can never enter deployment admission. A timeout, malformed or mismatched proof, active native
footprint, nonterminal evidence, or any ambiguity preserves the pending checkpoint and its same-ID
recovery path. A failed candidate does not veto later candidates.

Automatic deployment uses existing secrets only and follows the ordinary dev/test migration policy:
forward-only work is classified and recorded without requiring operator acknowledgement. Native
host and VM locks remain the deployment authority. The
[fast PR-to-dev/test plan](../plans/FAST_PR_TO_DEV_TEST_AUTOMATION.md) records live activation,
functional dev/test acceptance and the ten-candidate measurement under #5675. Repository tests prove support,
not live enablement. Coordinate an ongoing frozen acceptance run before loading the unit. Current
PG PR coverage transfers to the shared isolated native profile only after actual equivalent dev/test
execution is verified under #5675. Non-PG PR and bounded nightly checks remain; production promotion
is separately governed.

Repository support for an explicit deploy-machinery pause is provided by #6224. Use it only when
the deployer itself is unsafe. After the required owner OK is recorded on the governing host-change
Issue, invoke the reviewed controller tooling with the same private state directory as the LaunchAgent:

```bash
<reviewed-python> <reviewed-tooling>/scripts/postmerge_dev_test.py --pause \
  --state-directory "$HOME/.local/state/yggdrasil/secret-controller/postmerge" \
  --issue <deploy-machinery-issue-number> --until <future-ISO-8601-time-with-timezone>
```

Both a positive Issue number in this repository and a future timezone-aware expiry are required.
The local receipt links that operator-supplied Issue; this command neither checks Issue contents nor
requests additional host API permissions. It atomically stores the pause in the existing private
`postmerge-dev-test.json`, under the existing controller lock, without changing a retained candidate
or its native operation ID. A busy controller lock refuses the command; it does not interrupt an
already admitted native operation. Retry after the active tick reaches its recorded boundary.

While active, the controller skips candidate lookup, deployment, pending-operation recovery, and
heavy-test dispatch. Its existing heartbeat carries the pause to the liveness workflow, which reports
red `paused (#N, until T)` even when a recent dev verdict exists. Expiry is evaluated on every tick:
at or after the deadline the pause no longer blocks work, the next heartbeat omits the active pause,
and normal liveness checks apply. If `main` advances before another heartbeat arrives, the checker
reads the existing status history along at most 100 first-parent commits, including commits without
an admitted build. Incomplete, malformed, or inaccessible history reports red instead of assuming
that an earlier pause ended. A later normal heartbeat supersedes the earlier pause; delayed status
writes cannot refresh or extend their embedded observation and expiry. The expired receipt remains
in the checkpoint for traceability.

The existing private checkpoint also retains a heartbeat sequence and UTC clock floor. Each tick
persists them before dispatch or native work; delayed retries carry that same observation. Pause
replacement may shorten or extend its expiry, and the later sequence wins. A backwards host clock
refuses the command before effects instead of manufacturing a fresh timestamp. The checker rejects
conflicting sequences and reads across ambiguous same-second status pages; bounded incomplete
history stays red. A fresh installer or first invocation in a new private state directory creates
this metadata atomically. Valid legacy candidate checkpoints adopt it in place, preserving pending
operation IDs and last-green history. The released legacy protocol has normal heartbeats only;
unsequenced pause evidence is refused.

Retain the authoritative state directory when updating controller tooling. An existing lock without
its checkpoint refuses both installation and controller work, including after an interrupted initial
write. Recover the current authoritative checkpoint; do not delete state or restore an older copy to
reset the sequence. Loss or rollback of the entire authority directory cannot be distinguished from
a new installation locally and is not supported recovery. It requires reconciliation by the live
runtime owner under the existing activation authority, without granting the host new API scopes.
The manual mutating `--source-run N` path also requires `--state-directory` and obeys the same pause;
read-only `--source-run N --admit-only` remains usable without host state or deployment credentials.
Unloading or stopping the LaunchAgent is not a supported pause. A pause never gates or reverts a
`main` merge, grants production authority, or changes the no-database-rollback rule. Repository proof
does not activate this command on a live host or release the existing #6170/#3347 gates.

Target flow: [ADR-0068](../adr/ADR-0068-continuous-dev-delivery-flow.md) (owner-directed 2026-10-18,
parent #6207) keeps this controller running through deploy problems. A red candidate files a rolling
channel bug Issue and the next candidate proceeds. A hold pins the `dev` ref or engages a kill switch
with an Issue and an expiry. The supported pause above enacts D5 at repository level; the other
slices retain their own enactment and live-activation gates. An absent controller remains an alert.

RCA on 2026-06-29 (BuilderOps LearningSignal `lrn_20260629093241_59713bc1`) found that the system had **no deployment source-of-truth**. The observed reality:

- All three docker API stacks bind-mount a single shared host checkout (`./:/app`) — there is **no code isolation between channels**; every channel runs whatever is checked out in that one tree.
- Companion UI gateways are hand-started ad hoc via `nohup … &` from shell history — there is **no managed unit, no restart-on-failure, and no source-of-truth** for how a gateway is launched.
- API routes load at container start, so a deploy needs a container **restart**, not just a bind-mount/file update — a "pull without restart" silently serves stale code.

This document is the canonical spec that epic #2655 (deployment + environment-separation architecture) is broken out from. **The architecture decisions below are already made by the operator. Encode them; do not re-litigate them.** The §Implementation slices section maps the remaining work (S2–S7) to concrete targets so `feature-breakdown` can derive child issues.

## Operator-decided architecture (encoded, not open for re-litigation)

- **Target = Docker Compose + pinned image tags + a deploy script + managed gateway units.** No new PaaS is introduced.
- **Build-once / promote.** CI builds a SHA-tagged image once; each channel runs a *pinned* tag; the **image is identical across channels**; only config, data, and ports differ. There is no dev/prod feature fork (consistent with `docs/STATUS.md` and the repo-wide "one product, identical features" stance).
- **Full-environment downtime is authorized for the cutover** (S7). The cutover from the shared-checkout bind-mount model to pinned images may take all channels down briefly.
- **Auth↔topology** is reconciled by treating the local reverse proxy / bridge hop as a **trusted proxy** (trusted `X-Forwarded-For`) or by using host networking, while **untrusted callers stay rejected** (#2223 intent). The tactical fix already shipped in PR #2665; this document formalizes it (see §Auth↔topology decision).

## MVR-06 background-authority floor (MVR-06A, #3863)

Repository support is shipped; no channel has been advanced by this change. The floor is the
irreversible compatibility boundary for the delegated background-runtime role and the staged
background intent (`docs/MULTI_VAULT_RUNTIME/BIND_BACKGROUND_LIFECYCLES.md`).

- **Producer and order.** With `MVR06_BACKGROUND_CUTOVER=1`,
  `scripts/lib/instance_state_deployment.sh` runs
  `python -m app.instance.runtime background-authority-cutover --bootstrap-kind existing-install`
  in `instance-state-init`, last inside the proved stopped deployment window: after
  `principal-cutover` (MVR-03, the delegator), `mvr05-record-floor` (the MVR-05 channel fence it
  advances from), and `settings-rebind-install-dormant`, and before `deployment-finish`. The
  command refuses outside that window. It commits the `minimumRuntimeSchema=mvr-06` floor with
  registry schema v3 first, then the private `background-runtime-role.json` record, then the staged
  `backgroundIntent`. The wrapper always passes `--bootstrap-kind existing-install`; channel and
  native bootstrap are operator-run invocations of the same command with `--bootstrap-kind
  channel|native` (no wrapper wires them yet). Without the opt-in the wrapper runs nothing new and
  the channel stays at MVR-05. **MVR-06B (#3864):** immediately after the cutover, in the same
  stopped window, the wrapper runs `background-supervisor-handoff`, which retires the #3163 picker
  bridge into the singleton/explicit-empty background supervisor in one registry generation
  (idempotent once complete; a failure leaves the bridge authoritative and keeps the window
  stopped for repair). `instance-state-init` has no vault mount, so the proved stopped window is
  the worker drain there, and an env-only one-vault install resolves from its durable single
  `legacy_env_bootstrap` enrollment rather than from the env path.
- **Operator preflight.** Before opting in: the MVR-03 principal must exist (run the
  `MVR03_PRINCIPAL_CUTOVER=1` deployment first); the MVR-05 floor must be recorded; and, per
  KD-A42F26A9AD87 from #3862, the outbox must be drained or its writers stopped before any DEV/TEST
  rollout. After the cutover, `background-authority-show` and `background-binding-list` print the
  redacted role and staged-intent receipts.
- **Startup gate.** After the floor, the compose `watcher` and `worker` preflight require a complete,
  valid role and intent lineage before the process starts; the `api` preflight does not. Every
  pre-MVR-06 image refuses the v3 registry at its schema gate before registry or auth access.
- **Compatible rollback / roll-forward images.** Only an image that contains
  `app/instance/background_authority.py` (this change or later) may run a floored channel, in either
  direction. Rolling back to MVR-05D (`92e6740a4`) or older leaves API, watcher, and worker stopped at
  preflight; the floor is never lowered by a rollback and there is no database rollback.
- **Recovery.** Every cutover failure keeps the stopped window, because the wrapper cannot tell a
  compensated failure from an ambiguous one. A failure before the intent commits has already
  compensated its own role and floor, so the operator reruns the deploy or runs
  `deployment-release`. A killed cutover leaves a floor-qualified partial lineage that only a rerun of
  `background-authority-cutover` (idempotent, reusing any role it already wrote) completes. An output
  naming "compensation is unproven" means the registry and role state must be inspected before any
  release. A revoked background role (`background-role-revoke`) blocks the next background start
  until `background-role-redelegate`.

## MVR-06D many-binding dispatch floor (MVR-06D, #3866)

Repository support is shipped; no channel has been advanced by this change, and no deployment
wrapper runs it yet. The floor is the all-process compatibility boundary for many-binding
enrollment/start and the recoverable PostgreSQL claim/reconciliation state
(`docs/MULTI_VAULT_RUNTIME/BIND_BACKGROUND_LIFECYCLES.md`).

- **Producer and order.** An operator runs
  `python -m app.instance.runtime background-many-binding-activate --channel <c> --registry-path <r>
  --host-global-root <h> --quiescence-proof-path <p>` inside a proved stopped deployment window,
  after the MVR-06A cutover and MVR-06B handoff, after `alembic upgrade head` has installed the
  outbox claim columns (revision `fa06d0c00001`, inert nullable DDL), and before any consumer
  restarts. It refuses outside that window. Before writing anything it validates MVR-05's complete
  cutover receipt, the claim schema, that no undelivered unscoped compatibility row remains, and
  that no queue-state field exists yet; it then commits `minimumRuntimeSchema=mvr-06d` with
  registry schema v4 and a counts-only classification receipt in one generation. The first
  queue-state write (the first claim) can only happen after that commit.
- **Operator preflight.** KD-A42F26A9AD87 still applies and is now enforced: drain the outbox (or
  stop its writers and let the singleton worker settle) before activation — a pending unscoped row
  refuses it. On DEV/TEST the `MVR06_BACKGROUND_CUTOVER=1` opt-in and its preconditions come first.
- **Startup gate.** Every MVR-06A–06C image (MVR-06C `6da6e2342` and earlier) accepts only registry
  schemas v1–v3 and stops at its consumer-preflight schema gate before registry, principal, or
  vault access, so no older API/watcher/worker can interpret claim fencing or reconciliation state.
- **Compatible rollback / roll-forward images.** Only an MVR-06D-compatible image (one containing
  `app/services/outbox_claims.py`) may run a floored channel, in either direction. The floor has no
  compensation and is never lowered by a rollback; there is no database downgrade (the claim
  revision is forward-only).

## Environment matrix

The contract spans three channels: `dev`, `test`, and `prod`. The local Compose fallback can run them in
parallel on one host; the intended live topology assigns them to isolated Linux hosts. Their ingress
and operator access are governed by the qualified deployment profile; this document does not make
Tailscale a Model Access prerequisite. They
are isolated by DB name, vault binding, ports, and runtime-artifact paths — see `docs/ENVIRONMENTS.md`
for the environment-selection contract these values implement.

### Local Compose fallback matrix (verified 2026-07-06; not the live Product Runtime)

| Surface | dev | test | prod |
| --- | --- | --- | --- |
| `PKM_ENVIRONMENT` | `dev` | `test` | `prod` |
| Compose project | `pkm-dev` | `pkm-test` | `pkm-prod` |
| API (FastAPI, docker) host port | **18001** | **18002** | **18000** |
| Postgres host port | **15433** | **15434** | **15432** |
| Postgres DB name | `app_dev` | `app_test` | `app` |
| Companion UI gateway host port | **8111** | **8112** | **8113** |
| Gateway module | `serve_dev_page` | `serve_dev_page` | `serve_production_page` |
| Shared renderer | `render_index_html` | `render_index_html` | `render_index_html` |
| Vault mount → container `/app/vault` | none (no-vault posture) | Bifröst | Midgård |
| Runtime env / deploy-pin source | `config/deploy/dev.env` + compose env | `config/deploy/test.env` + compose env | generated `tmp/runtime.env` + `config/deploy/prod.env` placeholder pin |
| Container app code source | baked local image `pkm-app:dev-local` (app bind overlay opt-in) | pinned image (app bind overlay opt-in) | pinned image (app bind overlay opt-in) |
| Startup wrappers | `make dev-up` / `make dev-ui` (`scripts/dev/start_niflheim_ui.sh`) | `make test-up` / `make test-ui` (`scripts/test/start_bifrost_ui.sh`) | `make prod-up` / `make prod-ui` (`scripts/prod/start_midgard_ui.sh`) |

Anchors for the values above: ports/DBs in `docker-compose.{dev,test,prod}.yml`; the 2026-07-06 host recon recorded in #3124 / `docs/deployment/PINNED_IMAGE_CUTOVER/README.md`; gateway ports `_DEFAULT_PORT = 8111` (`serve_dev_page.py`) and `_PRODUCTION_PORT = 8113` (`serve_production_page.py`, with test 8112 set via the `PORT` env); vault names per `reference_three_vaults` (names are operator-owned and **never hardcoded**).

Notes on the current model:
- The repo app bind mount is opt-in through `docker-compose.app-bind.yml`; the standard dev, test, and prod Compose/deploy paths omit it. When explicitly enabled for a local hot-reload or exact-worktree UAT session, it mounts the selected checkout at `/app` and therefore is not code-isolated from changes in that checkout. `dev` otherwise runs the baked local `pkm-app:dev-local` image, while test and prod use their channel image pins.
- Companion UI gateways are declared as managed Compose units in the repo. The final #2698 public receipt records a production pinned-image deployment; this document has no fresh equivalent `dev`/`test` receipts and does not infer their current runtime state. The cutover guard checks gateway-unit participation in the recreate set on the configured deployment path.
- Production Compose fixes Companion's publish to `127.0.0.1:8113` and passes the matching explicit
  declaration `COMPANION_UI_BIND_HOST=127.0.0.1` into the gateway as one canonical producer pair;
  ambient shell configuration cannot widen or silently disable it. The production deploy wrapper
  fails before mutation if either half drifts. Noncanonical direct launches with missing or
  nonloopback declarations keep only the devUI routes closed while
  unrelated Companion health remains available. Port `18000` is direct API health/version
  diagnostics, not a supported devUI browser origin. The #4836 candidate's only canonical browser
  entry is `http://127.0.0.1:8113/devui/overview`; its page, Focus, and committed asset routes run
  in the Companion gateway and do not create a FastAPI presentation origin. It remains a candidate
  until the #4746 design/provenance and #4833/#4842 exact-ref browser receipts pass, and it becomes
  deployed truth only after its own deployment receipt.
- A partial build-identity foundation already exists: #2602 bakes `VCS_REF`/`BUILT_AT` into the image (Dockerfile ARG/LABEL/ENV), `get_runtime_version()` in `app/version.py` reads them (falling back to `git rev-parse` for local dev), `/version` returns `{git_sha, built_at}`, and `/api/health` carries a top-level `version` field. **But the `test`/`prod` `/app` bind-mount overrides the baked code**, so today those channels run the host checkout, not the image — the SHA marker can disagree with what is actually executing until the bind-mount is retired.

### Multi-vault instance-state rollout boundary

MVR-01A provides the dormant `app.instance.vault_registry` store and its private-file,
cross-process lock, CAS, physical-root identity, crash-recoverable transaction journal, snapshot,
and corruption-recovery contracts. MVR-01B now provides the protected channel-scoped
`/app/instance-state` named volume, the shared private `/app/instance-ownership` host ledger/key,
and identical fail-loud preflight for API, worker, watcher, and Heimdal capture watcher. The
`instance-state-init` producer verifies owner-only state before those consumers start; their
resolved registry path is `/app/instance-state/agentic-pkm/vault-registry.md`. It does not invent a
missing registry or ledger during consumer preflight. The host bind source is resolved before
Compose interpolation to the canonical absolute
`${XDG_STATE_HOME:-$HOME/.local/state}/agentic-pkm/instance-ownership` path for a non-root caller. The
root BWS systemd supervisor uses an explicit `XDG_STATE_HOME` when configured and otherwise derives
that same default from the validated runtime UID's passwd home, so it never selects a state directory
below `/root`; an explicit absolute `INSTANCE_OWNERSHIP_HOST_STATE_DIR` remains authoritative.
Separate checkouts and all three channel projects therefore mount the same ledger. Compose may not
create a checkout-relative substitute.
Every consumer rejects any active host-global deployment lease, including a lease owned by another
channel, before reading or mutating channel state.

The native host controller supports an explicit manual DEV/TEST MVR-01C authority cutover via
`python -m app.ops.postgres_deploy_host <channel> <candidate-sha> --existing-secrets-only`
with all three `--authority-cutover-binding`, `--authority-cutover-root`, and
`--authority-cutover-ownership-root` inputs. Supply only an already-qualified binding, its exact
existing host source and ownership-state root under the applicable nonprod mandate. These inputs
are protected values, retained in the existing root-private deployment request rather than public
receipts. An optional `--operation-id` binds reconnects to that exact manual request; it does not
grant setup or migration authority. The existing explicit forward-only acknowledgment, when
applicable, remains a separate operator input and is never inferred from cutover selection.

Before effects, native admission checks the configured pin/runtime source, actual existing
API/worker/watcher and applicable Heimdal writer mounts, channel instance-state volume,
initialized registry identities and authenticated physical ownership. The public instance runtime
readiness facade reads existing registry and ownership state with read-only locks, without
initialization, restoration, key recovery or permission changes. Missing, conflicting, pending or uninitialized
proof refuses; this route cannot discover, select, transfer or initialize a vault. The immutable
plan binds the selection and ownership source to the channel, candidate and operation before the
worker prepares. Each inherited Compose guard rechecks the request and selected configuration.
Native workers discard ambient MVR-01C binding/root variables and supply only the frozen request
to the existing public stopped-window producer. That producer retains the actual all-owner
inventory, drained-writer proof, rollback guards, deployment lease and finalization order.

Docker optional unset environment entries may be bare valid keys; duplicates, malformed entries,
and missing or conflicting required channel/source selectors refuse. Stopped content writers receive
identical proof. The canonical SQL/representation-only `migrate` producer is excluded from content
mount proof only when its migration-runner ownership, exact `run_migrations.sh` command, working
directory and absent entrypoint match, with no mounts except the optional managed read-only database
password file. A changed command, code/content/registry mount or foreign secret mount refuses rather
than gaining an exemption by service name or container state. This classification leaves the later
complete owner inventory and writer drain unchanged.

Qualification accepts the existing same-path content mount and the legacy `/app/vault` alias only
when each writer's selectors match its actual mount of that exact host source. It does not rebind
another vault. Docker's protected host volume ancestry need not be traversable to the runtime UID:
the root supervisor opens the already-qualified instance-state directory and passes that existing
directory descriptor to the separate runtime-UID proof child. The child reads the current private
registry in that view, with no ancestry permission/group widening, additional mount, initialization
or ownership recovery. Registry directory ownership/mode and identity are checked at the boundary;
missing or changed views refuse. Proof output stays private and never establishes cutover completion.

PROD, automatic and secret-bootstrap cutover requests are refused. Ordinary and automatic native
requests retain their existing wire shape and defaults. Join, status, lost-acknowledgment recovery
and supervisor restart require the same retained inputs. Interrupted nonterminal cutover remains
pending with its operation evidence and admission lock; healthy services or a quiescent census
cannot turn it into a failed or completed receipt, trigger replay, or authorize cleanup. A changed
binding, source, ownership-state root, channel or candidate cannot reuse the operation. Repository
support does not establish live Karakeep acceptance; the parent coordinator owns subsequent
qualified DEV/TEST operation and acceptance evidence.

Both `scripts/deploy_channel.sh` and `scripts/start_full_system.sh` invoke
`scripts/lib/instance_state_deployment.sh`. Before the first init or any lease/fence mutation, the
shared producer derives every dev/test/prod/native legacy owner from canonical channel and runtime
env sources, stopped or running Compose writer config and scalar stores, the native scalar store,
and the governed caller binding. It writes a private baseline only after two complete snapshots are
identical. The wrapper then installs a durable host-global deployment lease before its channel
restart fence, stops API/worker/watcher/Heimdal, probes dev/test/prod/native consumers twice, and
durably proves quiescence. Two new owner-source snapshots must reproduce the baseline exactly before
the producer marks the inventory drained and copies it to
`/app/instance-ownership/legacy-owner-inventory.json`; missing sources, config/store races, and
equal or nested roots across owner domains abort without seeding a partial set. A failure at any
stage after the lease/fence claim and before finalization — a live writer, a post-stop owner
validation failure, or any other producer stage failure — surrenders that same-run producer's own
host-global lease, public lease copy, and channel restart fence instead of stranding them; the
release is scoped to the exact controller identity (pid plus start token) that claimed the lease, so
it cannot disturb a lease still owned by a live or unrelated deployment, and a lease whose recorded
controller process no longer exists is reclaimable by the next `deployment-begin` instead of fatal.
The nonce-plus-inventory-digest proof
is required for restore, final export/preservation, and legacy bootstrap. Before the MVR-05 floor,
the producer also passes the SHA-256 of the final host receipt to the runtime. The runtime accepts
the Compose-mounted receipt only when its bytes match that digest; a stale or incomplete mount
projection waits briefly and then fails closed rather than being treated as an authenticated
inventory. The finalizer rejects an
incomplete, non-private, or unvalidated inventory, captures the final legacy fingerprint, imports it
on first volume or preserves it beside an established dormant registry, calls the host-global
legacy-owner bootstrap, creates a verified registry/ledger/key backup, and clears the fence.
`INSTANCE_STATE_RESTORE_PATH`, when set, is verified and restored inside that stopped interval
before finalization and consumer startup. Failure leaves the fence in place, so upgraded consumer
preflight refuses restart. Rollback to a previous image that predates `app.instance.runtime` is
selected explicitly by the deploy wrapper and uses a Compose-owned compatibility guard: it may
start only when neither the host-global lease nor any channel restart fence exists. Current images
always run the full authenticated runtime preflight; module absence outside explicit rollback fails
closed.

#### Explicit TEST dormant ownership preparation

The explicit TEST preparation-only entrypoint `prepare_test_dormant_ownership_window` reuses this
producer's owner baseline, two-pass stopped-writer inventory and database no-client fence. It
refuses foreign owners before any stop and returns after `deployment-bind-owner-proof`, retaining
the actual controller, lease and restart fence. It does not select principal/scalar cutover, the
MVR-05 floor, migration, finalization or startup. Ordinary deploy/start callers keep their existing
mode and never select ownership initialization.

This future operator route requires one exact clean native source revision and existing native
interpreter, matching runtime UID/GID, accessible existing private instance/host roots, actual live
controller start identity, and correlated native process/filesystem namespace. The read-only
`deployment-qualify-native` facade refuses a dirty/shadowed source, missing dependency, wrong user,
dead/zombie controller or unavailable view. A default image, code-only mount or visible numeric PID
is not qualification; this route installs nothing and grants no namespace or access privilege.
Native proof paths are produced directly, not rewritten from container proofs.

Qualification emits only a redacted context digest. Native begin consumes that original digest;
the existing private lease, restart fence, inventory, proof and owner binding retain the exact
source/root/revision/module origins and launcher/resolved-interpreter identity. Every later native
authority command revalidates that original context, including the separate initializer's lock-held
fresh and reserved-retry checks and guarded release. Missing, stripped, replaced or changed evidence
refuses without clearing the pending epoch or fence. The authenticated backup retains the original
proof bytes so interrupted cleanup cannot replace the qualified context after unlinking its live copy.
Native begin requires the same persisted context on every existing-claim path, including root-only
crash retry, and cannot upgrade an ordinary claim. Only a genuinely fresh begin with all lease,
compatibility, restart-fence, pending-reservation and canonical-proof evidence absent may retire a
validated private prior-window census; its directory is fsynced before the first new blocker.
Once claimed, missing or changed census/proof nonce or context refuses and preserves safety state.
If begin completes interrupted cleanup, it revalidates the original context and repeats fresh
admission/retirement under the same admission lock before creating a new nonce or root blocker.
The original context is checked again after retirement's fsync. Native prove/release/inventory
commands normalize expected private-input and durability errors to fixed redacted refusals, even
when one safety mirror is damaged or cleanup removes the last mirror. This changes error
presentation only, preserves remaining evidence, and leaves ordinary CLI errors unchanged.

Within that held window, the separate explicit `deployment-initialize-dormant-ownership` command
requires `--channel test`, existing `--instance-state-root` and `--host-global-root`, retained
`--vault-binding-id`, `--expected-registry-sha256`, canonical `--owner-receipt-path` and its current
`--expected-owner-receipt-sha256`, canonical `--quiescence-proof-path`, a disjoint private
`--backup-root`, and `--acknowledge-new-ownership-epoch`. It admits exactly one initialized dormant
registration with no ownership pair, under deployment → producer → ledger → registry locks. The
private existing-format backup package binds its absent before-image, prepared key/ledger and
acknowledged epoch; existing lease/restart-fence reservation evidence prevents a second backup
destination from minting another epoch. Partial reservations, missing packages and failed directory
barriers remain fenced, and exact retries repeat the publication/key/ledger durability barriers.
Ordinary begin, release, cleanup and finalization cannot erase a pending or indeterminate epoch;
generic restore and rotation reject the operation-specific package. Public results are redacted.

After the exact pair is authenticated durable, guarded `deployment-release` completes only this
preparation window. A separately authorized ordinary B47 producer must create its own compatible
proof; no manual state edit, migration retarget, B47 completion, live TEST repair or activation is
inferred. This source preparation does not itself authorize the future live operation or owner ACK.

#### TEST source-recovery instance-state preservation and explicit reconstruction

The TEST source-projection recovery reset preserves `pkm-test_instance-state`. It removes only
the managed `pgdata` and runtime-temporary projection volumes, because the instance registry and
host-global ownership ledger are durable authority rather than rebuildable runtime state. A
missing or corrupt registry remains a fail-closed consumer-preflight error; the normal deploy and
startup paths never create it as a side effect.

For the already-observed TEST total-loss case, the host controller exposes the explicit
`--reconstruct-missing-test-instance-state` operation. It binds the terminal failed successor and
completed source-recovery disposition as distinct operation identities, then binds both to a fresh
owner-inventory receipt and two-pass stopped-writer proof, the exact selected TEST authority tuple,
the existing host-global key/ledger, and the new candidate revision/image digest. The owner
inventory must cover the complete active TEST lease set exactly. A read-only native preflight
authenticates that set and its ledger digest before the recovery receipt or named-volume permission
step. It also re-observes the proof's native controller PID, start token, and execution namespace;
an exited, reused, or otherwise changed controller refuses without mutation. The mounted runtime
producer revalidates the same proof and ledger digest before any instance-state write, but does not
pretend that its container PID/mount namespace is the native controller namespace or require a
content-root mount. Physical root matching stays in the host preflight; the producer consumes its
proof-bound identity evidence,
then uses the canonical deployment-admission -> producer-transition ->
ownership-ledger -> registry-store order and the existing registry snapshot, checksum, and
legacy-export writers to materialize only receipt/ledger-proven dormant registrations. The result
is inactive-fenced and does not activate runtime authority or alter vault/source/database bytes.
The request receipt and result are byte-bound for crash-safe retries; changed candidate, source or
successor operation, disposition, owner evidence, proof, ledger digest, binding, root, channel, or
lock evidence refuses without mutation. Both recovery one-shots execute the request's immutable
candidate image selector rather than an ambient channel pin. A successful reconstruction is still
only a stopped-window producer: a separate fresh normal TEST deployment and the parent acceptance
gates remain required.

#### Legacy owner root namespace authority (#4539)

The owner-authorized decision recorded on 2026-08-30 is host-side validation (Option B). The
Mac/host producer validates legacy-owner roots in the host namespace where those roots actually
exist, including the existing identity, ancestor, collision, and post-quiescence checks, and emits
a private receipt bound to the deployment/quiescence proof. The Docker deployment helper consumes
that bound result and its opaque identity evidence; it does not directly resolve host-only paths or
re-run `root.is_dir()` inside `instance-state-init`.

A writer missing the legacy `/app/vault` alias can rely on another writer's mapping only
when both read the same settings path and contents on the same backing mount in the same
channel. The most specific mount covering the file determines which store the writer reads.
If Docker cannot establish sharing, each writer must resolve its own roots. Identical settings
in separate stores do not establish shared ownership.

After finalization, an API, worker, watcher, or Heimdal capture watcher whose selected canonical
root is visible through a container remount but has a different local inode may admit the already
registered active binding only by loading that same private receipt, validating its digest, channel,
binding, and canonical-path correlation, and authenticating its host identity against the active
ownership ledger. Finalization checkpoints the producer receipt digest in that private ledger
lease, and remount admission requires that checkpoint to match. Ordinary materialized-root admission remains the default; a missing, stale,
forged, foreign, ambiguous, unbound, or pending receipt fails closed without registry or ledger mutation.

This decision keeps the one-shot's ordinary mount set intentionally bounded. Ordinary deploy-selected Compose overlays
exclude `/Users`, `/Volumes`, and selected-vault mounts from `instance-state-init`; the selected-root
bind in the full-host overlay is for `api`, `worker`, `watcher`, and `heimdal-capture-watch` only. The rejected Option A—adding
broad `/Users` and `/Volumes` visibility so the container can re-check host paths—would widen deployment
authority filesystem exposure and is not part of the selected repair. If
`DESIGN_HANDOFF_APP_LOCAL_SETTINGS` is explicitly configured to a host-side path, including under
`/Users` or `/Volumes`, the deployment wrapper refuses before initialization rather than silently
treating that legacy source as absent. The bounded receipt handoff and regression proof shipped in
PR #5244 for #5235; this does not claim a live three-channel host deployment. The explicit MVR-01C
authority cutover is the qualified exception: its separately governed `authority-cutover` command
mounts the already-authorized `MVR01C_ROLLBACK_VAULT_ROOT` read-only at `/app/selected-vault` for that
command only. For ordinary deploy/start, the effective setting from the ambient environment or
`config/deploy/<channel>.env` is admitted only at the exact channel container path
(`/app/tmp/agentic-pkm/app-local.md`, or `/app/tmp-test/agentic-pkm/app-local.md` for TEST); host
paths, duplicate declarations, traversal, aliases, symlink-like paths, and other `/app` locations fail closed before the
deployment mutation window. Failure remains fail-closed: missing, changed, incomplete, forged, or unbound host
evidence cannot release the fence or mutate registry/ledger state.

#### Explicit DEV legacy-owner re-attestation

`python -m app.instance.runtime deployment-reattest-legacy-owner` is an explicit local
operator recovery command for a retained DEV schema-v1 owner whose old container parent-inode
chain is unavailable. Ordinary startup and legacy authentication continue to refuse that state.
The command establishes a fresh, receipt-bound ownership epoch; it does not authenticate the lost
chain or infer any previous effect outcome. It is not total-loss recovery.

Run it only inside the canonical producer's proved stopped interval, before MVR-05 floor admission
and `deployment-finish`. Supply `--channel dev`, the existing `--instance-state-root` and
`--host-global-root`, `--owner-receipt-path` and `--quiescence-proof-path` from that interval,
`--vault-binding-id`, the reviewed raw-file `--expected-ledger-sha256` and
`--expected-registry-sha256`, a private `--backup-root`, and
`--acknowledge-new-ownership-epoch`. The acknowledgement is a new authority decision about the
exact retained root/binding; a path or a backup alone is not ownership authority.

Admission requires one dormant registered owner, one matching active v1 lease, the existing
protected key, an authenticated sealed locator and root fingerprint matching the complete current
host inventory, and no tombstones, transfer/lineage, or interrupted rotation. TEST, PROD,
multiple-owner state, stale evidence, and lost root/key/registry identity are refused. The recovery
container consumes the existing host receipt without gaining broad host-root mounts. Missing or
inconsistent last-good, checksum, or legacy-export artifacts are refused without implicit repair;
the recovery lock does not heal any registry evidence before admission or backup.

Under deployment → producer → ledger → registry locks, recovery saves the unchanged registry
artifacts, ledger, and key into an owner-only backup. Its authenticated `manifest.json` binds a
fresh epoch, the explicit decision, before/after digests, and the current stopped-window receipts.
That verified evidence becomes durable before atomic ledger replacement. Only the single lease's
current ancestry and owner-receipt provenance change; registry, key, sealed locator, root identity,
and binding stay unchanged. Public output contains no key material or host paths.

After interruption, retry with the same inputs, private backup, and still-valid deployment window.
A partial backup can resume only when its existing bytes agree. A complete receipt admits exactly
its before or after ledger bytes; changed registry, key, inventory, deployment epoch, or ledger
fails closed. Do not delete authority artifacts to force a retry. If the old deployment window has
ended after successful ledger replacement, use the normal canonical deployment path to revalidate
current ownership; this command does not replay across epochs.

The command leaves the restart fence and deployment lease held and never starts writers, changes
vault files, or migrates SQL. Successful recovery is not activation: normal floor admission and
`deployment-finish` must still validate the recovered ownership under the stopped proof, and the
separately authorized deployment performs runtime startup and functional verification.

MVR-01C cuts registry authority over only by committing one complete rollback floor into the same
locked registry generation. That generation names one validated scalar rollback binding, refreshes
the current legacy projection, records the roll-forward fork revision, and proves both the
authenticated mutation-filtering gateway and the deny-by-default native guard. A partial or missing
proof leaves `authority: dormant` and every registration producer sealed.
The cutover runs before deployment finalization clears the host-global lease/restart fence and
requires the same bound quiescence proof, drained-owner inventory, producer-transition lock, and
exact active ownership coverage. Pending ownership or an unmatched selected-root filesystem
identity therefore blocks the authority revision.
Deployment finalization takes that same producer-transition lock before it can clear the proof,
lease, or fence, so it cannot race past the authority commit. Newly unsealed registration
producers reuse a unique pending reservation for the same physical root and recover a
registry-committed pending lease on retry; crashes on either side of the registry commit do not
mint a second binding or strand ownership.

Supported container rollback into a previous scalar image uses
`docker-compose.scalar-rollback.yml`: the old API publishes no direct host port, the base
companion UI is disabled, the real companion picker select/initialize routes are denied, and the
old API is reachable from the host only through the authenticated gateway. It mounts only the
selected content root at `/app/selected-vault`. `deploy_channel.sh rollback` detects a target
commit that predates `app.instance.runtime`, requires the explicit binding, absolute selected root,
gateway credential file, and a private `0600` netrc proof credential for one matching gateway user
before changing the pin, derives the trusted-current and
previous-image refs from the current/target pins, and then starts only the guard, old API, and
gateway through that overlay. Scalar mode keeps the capable current-image pin as its durable guard
identity and records the old target in the rollback anchor; a failed or restarted establishment
therefore resumes the guarded mode instead of attempting a session-blocked broad-stack restart.
The current guard adopts an existing authenticated session only when its binding, registry
revision, selected root, export, and policy hashes exactly match the retry. The gateway uses the
channel's managed restart posture; deployment records success only after the provisioned proof
credential reaches the old API health endpoint through that live gateway. The legacy projection translates only that
registration's host path to the container alias and authenticates both the canonical registry
export and translated projection, so roll-forward restores the original binding identity rather
than adopting a container path. The ledger validates that alias by its materialized physical-root
fingerprint while separately authenticating the sealed host path and ancestor lineage; container
ancestor names are never treated as host authority. A current guard image revalidates the host-mounted base, overlay,
and nginx bytes that Docker actually activates (not image-local copies), materializes the exact
legacy projection, and installs a host-key-authenticated scalar session before the old API starts. That
trusted one-shot guard alone receives writable ownership state so it can take the shared lock and
sign the session; the previous-image API receives no ownership/key mount. The durable session excludes
current registry writers for the lifetime of the old image; the old image receives neither the
host key nor a writable registry mount. Scalar admission and `deployment-begin` share one
host-global lock. The canonical deployment lease and a runtime-admission lock live in a key-free
host-global control directory mounted read-only into the old API. The old API takes the shared lock,
checks that the lease is absent, and carries the lock across exec; deployment quiescence proof must
take the exclusive side, which catches an API admitted before lease publication. Native rollback currently fails closed: the root-owned
`scripts/scalar_rollback_native.sh` launcher never starts an old image until an authenticated
mutation-filtering boundary equivalent to the Compose gateway exists. A filesystem sandbox alone
is insufficient because it cannot exclude a bypass listener. A binding-keyed
`minimumRuntimeSchema` floor blocks scalar API/worker startup before database or queue work. On
roll-forward, the authenticated session and unchanged registry revision must agree before
rollback-period metadata and last-active state become the next registry revision; divergence
preserves both sides without recreate. The importer is not a free-standing runtime call:
`MVR01C_ROLL_FORWARD_LEGACY_PATH` asks the normal deployment producer to run
`scalar-rollback-roll-forward` only after its host-global lease, restart fence, stopped-writer
proof, and drained-owner receipt are durable, and before `deployment-finish` permits recreate.
Roll-forward and finalization use the same host-admission then channel-producer lock order.
Deployment begin treats the claimed lease as the retry journal for an interrupted channel-fence
projection. Finalization records its result in a cleanup-phase lease before removing the restart
fence and proof. A root-level compatibility block occupies the exact shipped v2 lease path through
cutover and cleanup, preventing a running v2 helper from creating overlapping authority; it is the
last authority artifact removed. Registry generation and scalar-session retirement
share their existing crash journal; interruption recovers the pre-merge session for retry or the
complete committed generation without a stranded stale session.
An already-durable root-level v2 lease remains a blocking authority during upgrade. Only a dead
same-channel `claimed` controller is migrated by publishing the public v3 lease, matching fence,
and root compatibility block without an absence gap; live or `proved` v2 state stays fail-closed on
its original recovery path.

### Target

| Surface | dev | test | prod |
| --- | --- | --- | --- |
| Container app code source | **pinned image tag** (no repo bind-mount of `/app`) | pinned image tag | pinned image tag |
| Image | `ghcr.io/<owner>/pkm-app:<sha>` (identical image, all channels) | same image, different tag pin | same image, different tag pin |
| Pinned tag recorded in | `config/deploy/dev.env` (or equivalent per-channel deploy pin) | `config/deploy/test.env` | `config/deploy/prod.env` |
| Config/data/ports | unchanged from current matrix (only differ by config, not by code) | unchanged | unchanged |
| Gateway | managed unit (container or `launchd`), recreate-on-deploy, restart-on-failure | managed unit | managed unit |
| Vault selection mounts | `/Users` + `/Volumes` retained for runtime consumers (#2310) | retained for runtime consumers | retained for runtime consumers |

The target keeps the **ports, DB names, vault bindings, and the `dev/test → serve_dev_page`, `prod → serve_production_page`** split exactly as today. The vault-selection row is consumer-scoped: ordinary deploy-selected overlays retain selected-root runtime mounts for `api`, `worker`, `watcher`, and `heimdal-capture-watch`, while `instance-state-init` receives no selected-vault mount. The explicit MVR-01C authority-cutover command remains the qualified exception and mounts its already-authorized `MVR01C_ROLLBACK_VAULT_ROOT` read-only at `/app/selected-vault` for that command only. The only other changes are: (a) the app code arrives as a **pinned image** instead of a live bind-mount, and (b) gateways become **managed units** instead of `nohup` processes. Everything that varies between channels stays config/data/ports — never a code fork.

## Build-once / promote model

The pipeline builds an image **once per commit** and promotes the *same* image artifact across channels by moving a tag pin. This replaces the "all channels run one bind-mounted checkout" model.

### CI deployment automation posture

The post-merge path consumes a successful `App Image Build` run for a `main` push.
`.github/workflows/postmerge-dev-test.yml` validates its exact run, repository, SHA and existing
TTS proof artifact, then publishes the SHA/digest identity. This Actions job has read-only
permissions and no deployment credentials. Its green result proves admission, not deployment.
The source run's SHA is authoritative; `workflow_run`'s own `github.sha` selects trusted
orchestration code on the default branch and is not the candidate identity. See the
[GitHub event contract](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run).

Image proof uploads include the producing run and attempt, with an attempt-specific artifact
name. Admission selects the most recent successful app-image job from the authoritative run's
job history and validates that job's exact proof. Rerunning all jobs therefore selects the new
image proof; rerunning only another failed job can reuse the already-passed image job without
an unnecessary rebuild or commit. A missing newer image proof cannot fall back to an older one.
Existing first-attempt proof artifacts remain compatible when the job history confirms that
first attempt produced the image.

The existing private macOS host controller runs `scripts/postmerge_dev_test.py --latest` every
60 seconds. It independently revalidates the latest build and its artifact, then calls the native
existing-secrets-only boundary for `dev`, qualifies that exact dev operation with the heavy profile,
then promotes to `test` only on a pass, with the same SHA and image-index digest. No new human approval, Actions environment or self-hosted PR runner is required. Deployment
retains the existing host-controller and VM channel locks, supervised worker, request journal,
health/readiness/version, fleet and browser UI gates. Before `committed`, the native worker enters
`verifying` and runs `app.ops.pg_acceptance` with the product part of the acceptance selection
transferred from the GitHub PG job. Required selector absence, skip/xfail, assertion failure, unavailable
dependency, per-test 120-second timeout or the finite 90-minute native aggregate deadline prevents acceptance.
The aggregate budget is owned by the shared profile and included in its selection hash; there is
no per-host override. A trusted Docker attach timeout emits only the fixed
`profile_deadline_exceeded` native journal signal before owned cleanup, without raw command,
output or credentials. Incomplete output still refuses acceptance. The observed parent run with
457 passes and no envelope establishes incomplete execution; aggregate expiry was its leading
inference, not a captured historical exception. Actual equivalent DEV/TEST acceptance is verified by the dated #5675 receipt above.
Observed selected/pass counts are evidence, not a permanent test-count gate.

Automatic DEV/TEST image-cache reclamation is temporarily paused. A retained operation request can
reference an image that has no current container, pin, or admitted-target reference, and some
host-only attempts have no complete native inventory. The optional cleanup emits a fixed warning and
continues the unchanged deployment and image-pull gates without removing images. Manual and PROD
paths remain outside this cleanup. This preserves retained attempts, but images can accumulate and
consume disk space: continue the existing capacity monitoring and use only separately qualified
operator cleanup. Restore bounded automatic reclamation only after a complete, stable proof covers
retained host and native attempts, including legacy UNKNOWN operations and source-installation
attempts whose image was cached before native admission. Do not infer an empty protection set from
missing native evidence. The mandatory restoration and capacity-proof contract is tracked in #6521.

#### Planned complete DEV/TEST image retention and capacity admission

**Target contract, not installed behavior.** The change in
[#6520](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6520) pauses automatic removal
only after its source is installed. Preserve that pause until the producer, inventory and
capacity changes below are delivered and the separate DEV and TEST adoption proof passes.
This plan does not establish installed source, a successful deployment, the outcome of an old
operation, or permission to remove any current image.

The present deployment path has several distinct authorities:

- The host's `HostSecretOperation` journal records operation, kind, target and lifecycle stage,
  but an older deployment entry does not itself bind a complete image plan or digest.
  `deploy_from_host` holds the existing host controller lock while sending the plan; loss of
  the reply is not evidence that the native receiver did nothing.
- The native `DeployJournal` retains per-operation requests and, where admitted, UNKNOWN
  tombstones containing a validated plan and fingerprint. Source installation uses its separate
  source-installation owner and receipt namespace. The source transaction's `_verify_candidate`
  **inspects** an already cached image; it does not perform the preceding cache pull.
- `scripts/deploy_channel.sh::pull_channel_images` performs the ordinary Compose pull after
  candidate and previous-pin handling. Native activation also sees all Docker containers and
  the existing current, previous and migration pins. The current optional reclamation census
  does not prove the complete retained-operation set.
- An operator-controlled source-recovery carrier has also pulled an immutable public image
  directly before its Source RPC ([source-attempt evidence](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6170#issuecomment-6490153505)).
  That observed carrier is session-owned, not a checked-in
  deployment producer. Its history cannot be reconstructed from absence of a native receipt.
  Replace that route with a supported repository-owned producer before relying on complete
  accounting; do not promote a transient carrier into a second source of authority.

The supported source pre-pull must fsync an immutable, value-free binding of operation ID, channel,
revision, official repository, index digest and qualified Docker store into the existing durable
operation authority **before** the pull. An ordinary host deploy or source-persistence request
must bind the same operation and exact image identity before cache-affecting dispatch; its host
record may leave the store unscoped when the native receiver has not yet qualified it. In that
case every store the operation could have reached must protect that digest until authenticated
evidence narrows the scope. Reapply this protection when a possible store is later discovered,
remounted or cloned; do not limit it to daemons active at the original dispatch. A missing possible
store, or an unresolved mapping from the digest to image IDs and aliases, prevents reclamation
wherever protection cannot be proved. Capacity
admission must separately qualify the actual effect store and all potentially affected resources
before dispatch; an unscoped host record does not establish capacity admission. The admitted
native request and source-installation owner/receipt must match the image identity. A changed binding,
including two digests for the same source SHA, is not the same request. A source pull that
fails, loses transport or has no native receipt retains its binding and its uncertainty; it is
never automatically replayed. The migration must identify the actual supported callers and
account for the previously used operator-controlled path, rather than assuming all earlier
pulls entered a native journal.

The repository-owned source producer retains an image intent before publishing its source owner,
an image binding before pull, and a pull-completion companion only after a verified response.
Recovery can close a source installation before backup when its exact intent and absence of a
channel owner are proved, while retaining the image evidence. A `source_pull_unresolved` refusal
describes the source installation only: it does not prove that the Docker pull has terminated or
permit its possible capacity budget to be removed from admission accounting. An already cached
(non-pull) installation publishes no image intent; when its owner has no receipt, no image
companion at all and no channel owner, recovery closes it before backup as
`source_transaction_unrecorded`. Any image companion without an intent stays unresolved. Inventory must preserve orphan intents and all retained companions
even after the source owner becomes terminal. A missing or malformed companion cannot establish
a negative outcome. The new pull is closed by default until the capacity guard is delivered;
an already cached verified candidate remains usable. Do not retire the existing operational
pre-pull route or claim live adoption until producer, protection and guard are installed and
separately verified on each channel. Manual DEV/TEST host deploys require an immutable image
digest from the verified build before cache-affecting dispatch.

For old host-only or pre-admission UNKNOWN operations without a bound digest, authenticate and
retain the original operation-bound request or other existing owner evidence if it exists. Record
any resulting compatibility evidence through the existing authority without rewriting historical
outcomes. If the original digest cannot be proved, its possible image set is unbounded: automatic
deletion remains disabled on the affected store, or on every possible store if its store binding
is also unknown. A list of images currently present is not proof that a missing unknown
digest cannot be pulled later. This restriction is separate from a replay fence, which can prevent
replay without determining the old outcome.

The future reclaimer must identify each actual Docker daemon and data-root store, then construct
a complete protection snapshot for all channels and writers that really share that store. DEV
and TEST have been observed on separate guests with separate local Docker daemons; do not infer
a shared Docker store from their potentially shared underlying Proxmox thin pool. For each
store, include all retained host/native operation bindings and source attempts, native requests
and tombstones, source owners and receipts, admitted candidate, current/previous and
pending-migration pins, rollback references and every running, stopped or created container.
It must authenticate provenance, prove inventory completeness, retain same-SHA/different-digest
identities and bind the snapshot to the daemon and lock generation. Existing shared source
reservations exclude a source installer taking the exclusive reservation, but shared reservations
alone do **not** exclude another ordinary caller. The implementation must coordinate every
participating writer in a fixed lock order or use an equivalent fenced snapshot through each
removal. A pre-pull-to-Source handoff may release a lock only after the intent is durable and
visible to the reclaimer; it must not deadlock by recursively taking the installer's lock.

Missing, malformed, partial, unauthenticated, changing or cross-channel-inconsistent evidence,
an unaccounted producer, a changed store or an unknown lock state yields a finite skipped result
and no removal. Once the complete snapshot is proved, the positive path may remove no more than
eight exact, unused official image IDs in one pass, each by non-force `--no-prune`, with a fresh
protection and image-identity check under the same fence. A tag alone, a different-repository
alias or a stale inventory is insufficient. No volume, application, database, vault, pin or
retained receipt is a cleanup target. The normal deployment must continue when optional cleanup
is safely skipped; a real pull or deployment error remains a failure.

The future capacity guard must admit each governed DEV/TEST cache-affecting pull before it starts:
source pre-pull, deployment, source-persistence, source diagnostic and operator restoration.
Qualify the actual Docker and containerd stores and staging locations, affected root and tmpfs
filesystems, and the shared pool's data and metadata. Configure byte and inode floors separately
for each channel, together with a conservative per-pull budget based on measured image and
unpacking demand plus margin. Qualify these values against actual candidates and hosts; DEV's
observed 30-GiB operating margin is not an implicit TEST default.

Coordinate participating pull writers through the existing operation authorities and a common
per-guest admission fence with a documented lock order. A guest-local fence does not exclude the
other guest. For the shared pool, each admission must account for the configured budgets of all
pulls that could overlap, including unresolved pulls, in addition to a pool margin. The two-guest
case may conservatively count one full configured budget for each guest at every admission, if all
participating paths are limited to one pull per guest and both guests can obtain fresh authenticated
pool data and metadata measurements for the same qualified pool. Configure and enforce a finite
maximum measurement age. This avoids a separate capacity registry; another mechanism
must demonstrate equivalent coordination. If the relevant store, writer coverage, measurements,
policy or budget cannot be qualified, refuse the new effect before dispatch with a finite,
actionable reason. Bootstrap and configuration producers must supply the policy before this guard
is enabled.

Measure and alert on low guest bytes/inodes, low pool data/metadata headroom and unavailable or
stale measurements even when no new pull is requested. Stop admitting new pulls when the policy cannot be met; retain existing
operation evidence and provide a documented way to add capacity or perform a qualified exact-image
recovery. After a lost pull response, its possible capacity use must remain accounted for until
authenticated quiescence is established: closing a client or retiring a source-only owner does
not prove dockerd stopped. The one-pull-per-guest limit must survive client, supervisor
and host restarts: retain and check existing durable operation evidence, and admit no subsequent
pull on that guest until authenticated quiescence proves the earlier work no longer writes. Verify a crash with a
continuing Docker pull, a new request and restart. Provide a bounded, documented operator recovery
that can establish this quiescence without replay, for example a qualified daemon restart and cache
consistency check when those also prove any containerd/snapshotter work ended. Quiescence can end
the capacity charge but does not establish whether the image pull succeeded or changed the cache;
retain UNKNOWN effect status and digest protection until independently resolved. Cached, already
verified source images must remain usable.

This is a coordinated admission and early-warning policy, not a hard storage reservation or quota.
Measured image demand is an estimate, and unmanaged writers, unexpected unpacking growth, a changed
store or pool, and already-running effects can cross a margin between observations. State these
limits in diagnostics and live acceptance; do not claim that the policy prevents every disk-full
condition. It changes neither the complete retained-image protection requirement nor the pause on
unsafe reclamation. This target is not yet installed or adopted.

The ordered implementation and acceptance work is:

1. [#6523](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6523) — bind and retain exact
   source-preparation and host deployment identities before pull or dispatch, including legacy
   compatibility and the cutover of the external pre-pull producer.
2. [#6524](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6524) — use a complete,
   cross-channel retained-operation snapshot to restore bounded exact-ID reclamation after
   #6523 and the temporary #6520 fix are delivered.
3. [#6525](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6525) — implement qualified
   capacity admission, concurrent-writer budgeting and alerts after #6523 provides the supported
   producer. Every supported pull path must adopt the resulting guard.
4. [#6526](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6526) — qualify the exact
   candidate and digest, demonstrate positive and refusal cases on DEV and TEST, verify protected
   images and service health, and record operation-bound adoption evidence before retiring the
   pause. Current-head unit tests or a health response alone are not this acceptance.

`app.ops.pg_acceptance_runner` creates an operation/channel-owned pgvector container with a
network-none namespace and tmpfs database storage. The test container shares only that namespace;
PostgreSQL is loopback-only, with no published port or route to persistent channel resources. The
candidate has a readonly image, dropped capabilities, no host/Docker sockets or deployment env,
and a scratch vault. Exact-SHA Git resources supply tests, UAT seed and required documents read-only;
application Python files stay baked in the admitted image and are checked against exact Git blobs.
The existing app-image producer supplies Git and pytest-timeout. Image revision, admitted digest,
container image ID and resource tree must agree before a pass is accepted.

The profile is `postmerge-pg.v2` (#6813). It runs the 52 product selectors in two shards:

- One collection fixes the node set. Each shard is an owned child process that gets explicit nodes, its
  own database `app_test_<n>` on the disposable server, and its own scratch vault.
- The run passes only when the shards together passed exactly the collected nodes, each once. A missing,
  repeated, renamed, skipped or unfinished node refuses the run, and so does a shard without a result.
- The other shard still finishes after a failure, so one run reports every failing test.
- The tests container runs with Docker's init process, because the parent ends owned process groups and
  something must reap their orphans. The runner checks this before start.
- The 13 Builder System selectors run in `.github/workflows/postmerge-builderops-pg.yml` and are not
  part of v2. See `docs/development/TEST_STRATEGY_HOT_PATH.md :: Builder System PG acceptance`.

#### Changing the PG acceptance profile

The profile is a contract between the Mac controller, the DEV and TEST supervisor sources, and the
candidate image. The image changes on every merge. The other three change only with an installation.
A selector change moves `SELECTION_HASH`, so all parties must agree on the new value.

For the step from v1 to v2, the image also accepts the exact v1 binding of an installed v1 supervisor.
It then runs the 65 v1 selectors in one process and returns a v1 envelope. Actions likewise still reads
v1 channel receipts. A merge alone therefore changes nothing on DEV or TEST. The order is:

1. Merge. The v1 chain keeps running unchanged, and the Builder System workflow starts.
2. Let the running candidate finish through TEST, then pause the controller. Before you install, read
   the controller checkpoint: it must be terminal, and not a DEV pass that still has to go to TEST. The
   new tooling cannot resume a v1 stage that is `started` or `pending`. In that pause, install the DEV and TEST supervisor sources and the
   controller tooling from one reviewed SHA that contains v2. Switch all three before resuming: a v2
   plan is refused by a v1 supervisor and the reverse.
3. Resume. The next candidate runs v2 on both channels. A v1 DEV pass cannot admit TEST under v2, so do
   not pause between the DEV and TEST stages. A finished v1 TEST stage stays valid. From the first v2
   operation the change is roll-forward only: v1 source cannot read a v2 request or receipt in the
   journal, so repair a problem with a newer v2 source, not by reinstalling v1.
4. Remove the v1 bridge (`pg_acceptance._serve_v1_supervisor`, `V1_SELECTORS`) and the v1 branch in
   `postmerge_dev_test._require_recorded_pass`. The pinned retained profiles stay.

Do not change `SELECTORS` or `BUILDER_SYSTEM_SELECTORS` before step 2 is complete. The bridge would
refuse, and both channels would turn red. If a host has an acceptance memory policy, requalify
`pg_tests` first, because two test processes run at the same time. PROD plans carry no profile and are
not affected.

The native PG, web, and journaling resource producers export the same immutable public resource
closure, including `docker-compose.yaml`, `docker-compose.scalar-rollback.yml`,
`ops/scalar-rollback/nginx.conf`, the executable `scripts/scalar_rollback_native.sh`, and the
three executable native principal-fence producers `scripts/deploy_channel.sh`,
`scripts/export_runtime_env.sh`, and `scripts/start_full_system.sh`. Each asset is copied from the
candidate Git tree, mounted at its canonical `/app` path read-only, and included in the
source-bound manifest; missing or changed bytes refuse the profile. The MVR-06D older-runtime floor
proof uses the byte-exact fixture at
`tests/fixtures/mvr06c_vault_registry.py`, pinned to commit
`6da6e2342ef362319e7810abd1c9370cb2ebe89d`, 179307 bytes, and SHA256
`05f1c222efca81a39a36e30c4099c3c0120524344aa978585612a5c970ea238a`; it does not invoke Git,
history, or network access. This closes required inputs only: the all-pass selector inventory,
120-second per-test watchdog and complete all-pass envelope remain unchanged. The shared native PG
attach limit is a provisional finite 5400-second (90-minute) calibration, bound in the existing
selection hash; setup and cleanup remain separately bounded and any measured DEV/TEST capacity
evidence must distinguish this calibration from observed complete-channel acceptance.

The existing native receipt binds profile version/selection hash, result, source SHA, image digest,
channel, operation ID, resource tree, image ID and report hash. Cleanup inspects exact resource IDs
and matching ownership labels; interrupted verification is reconciled under the same native lock
and cleans only that operation's resources. Missing/foreign-profile or smoke-only terminal history
cannot establish PG acceptance. An unclean or indeterminate attempt remains unknown; a known failed
candidate does not veto a later candidate. Actual both-channel equivalent coverage and owned
cleanup are verified on #5675; that evidence establishes the GitHub PG coverage handoff. Permanent
controller activation is recorded separately and does not alter production promotion authority.

Retained automatic terminal history from the two `postmerge-pg.v1` profiles (3600 and 5400 seconds) is
a closed, read-only compatibility case. Each is a literal entry in `pg_acceptance.RETAINED_PROFILES`
that no selector change can move. Native journal, fresh-prepare fallback, archive/supersession, and
source-preflight readers may qualify only the exact original request/receipt pair, preserving its
canonical payload, profile hash, fingerprint, and bytes; a complete committed envelope is
historical evidence only, while failed or aborted history supplies no acceptance. Incoming plans,
new workers and receipts, current success/reuse, and transport joins remain strict to the current
profile. Missing, nonterminal, unknown, foreign, replayed, or tampered history is
refused, with no old pending replay or general legacy-policy registry.

Automatic requests bind `image_digest`, `automatic=true` and the fixed verification profile into
the existing native journal.
Compose uses `repository:SHA@sha256:...` through `APP_IMAGE_DIGEST_SUFFIX` in the channel pin.
Fleet verification checks the actual container image IDs against that digest, including workers
and gateways. A failed deployment restores the prior pin's digest where existing recovery allows
image compensation; it adds no database rollback. Manual requests retain their original wire
format when the new fields are absent. See [Compose image references](https://docs.docker.com/reference/compose-file/services/#image).

Before credential materialization or channel mutation, automatic mode classifies migrations and
validates any pending work against the exact candidate. Forward-only classification follows the
ordinary non-production policy and requires no operator acknowledgement in dev or test. Its existing
failure handling retains the compatible target instead of implying a database rollback. Automatic
mode cannot bootstrap secrets, supply a migration acknowledgement, inherit an acknowledged request
or deploy production. PROD keeps its existing target-bound acknowledgement; no BWS admin-writer
qualification is added to existing-secret reads.

The private mode-0600 checkpoint is a derived attempt cache, not deployment authority. It avoids
redeploying an already processed build and resumes a dev-verified candidate at test after a host
restart. An interrupted stage uses native same-request terminal reconciliation; unknown or
mismatched evidence cannot start a fresh operation or advance the candidate. Failures emit bounded
SHA/digest/run/channel/result JSON in the private controller log. A newer candidate can supersede
an older one before deployment begins; a started chain completes with its original identity.

Terminal native `dev` and `test` verdicts also dispatch
`.github/workflows/postmerge-channel-bug.yml` with the exact SHA, digest, build attempt, operation
receipt, gate, and previous green SHA (#6223). The existing private checkpoint retains per-channel
last-green SHAs and records dispatch intent before calling Actions. An unknown or failed dispatch
is reported as such and is not replayed after restart; later candidates still proceed. A retained
checkpoint with no prior green records an explicit unknown baseline instead of inventing a range.
The controller's approved client still needs only Actions read/write, Contents read and Metadata
read. Its outbound boundary validates the closed public receipt before dispatch; unrecognized
retained fields fail reporting without transmission. The main-only workflow uses its own short-lived
`GITHUB_TOKEN` for Issue writes; it never receives deployment credentials or runs candidate code.

The workflow validates main ancestry, the exact successful admitted workflow attempt and receipt identity,
serializes its consumers across both channels, and opens or comments on one bot-owned, channel-marked rolling bug. Later
green evidence comments and closes that Issue; a later failure reopens the same Issue. Candidate ordering and successful
workflow receipts reject delayed red/green events. A terminal-evidence fingerprint in workflow
metadata also rejects conflicting replays after a first green before any bug exists. Successful
earlier reporting attempts remain authoritative after a failed or running rerun; unreadable or
incomplete attempt history refuses Issue mutation.
An edited rolling bug keeps working (#6837): when its body has no event block, the newest event in the
bot's own comments is used, and with neither the new verdict restarts the history. A present but
malformed block is still refused, and every refused run prints its fixed reason.
Human-authored or other-channel Issues are not mutation targets. Generated bugs are failure intake;
readiness requires a bounded repair contract. Actions failures remain visible in their workflow run
and never gate main merges or replay deployment. This is repository support; live activation and
qualification retain #6170 and #3347's operator gates.

Channel-ref repository support (#6226) reuses that trusted-main workflow, with a separate
`record-channel-ref` job. The Issue job retains Contents read; only the ref job has Contents write,
alongside Actions read and Issues read. The ref consumer admits only the repository owner's
main-branch dispatch and reads back its exact workflow identity. It reuses the source loader to
authenticate the candidate's successful historical build attempt, selected image job, digest and
artifact. Candidate code, deployment credentials and a host Contents-write permission do not enter
this boundary. The host client's approved scope remains Actions read/write, Contents read and
Metadata read.

A green dev verdict creates an absent `dev` ref or advances it with `force: false`. A green native
test deployment may do the same for `test` only with a retained, digest-checked artifact containing
that exact candidate's green dev receipt from a successful workflow attempt. The current dev
acceptance validator applies to that receipt, including its heavy-test evidence. The single Actions
concurrency group prevents simultaneous consumer effects, but does not promise dispatch order:
reordered, cancelled or replaced requests cannot substitute for the artifact. Successful earlier
attempts remain valid after later reporting reruns. A stale candidate, non-fast-forward move,
foreign receipt, missing/expired evidence or incomplete history refuses the affected operation.
`main` and `stable` are never mutation targets.

For a deliberate dev-ref hold, the repository owner opens a linked Issue whose body starts with
this exact marker and the current full `dev` SHA, followed by the technical reason:

````text
<!-- postmerge-dev-hold:v1 -->
```json
{"sha":"<current 40-character dev SHA>"}
```
Technical reason and release condition.
````

The request becomes active when a ref job reports `channel_ref: held`, the matching SHA and the
Issue URL. If an earlier ref move wins during activation, the mismatched pin fails loudly; reconcile
the Issue's documented pin against the actual ref before relying on the hold. An absent dev ref,
malformed or ambiguous hold, failed Issue read or incomplete listing also refuses advancement.
While the acknowledged hold Issue remains open, later candidates and their verdict artifacts are
still recorded and deployments continue; this is distinct from the expiring machinery pause.
Close the linked Issue to release the hold. The next green dev request, or a rerun of the latest
held dev workflow, can advance the ref by fast-forward.

Every ref effect requires exact readback. If a ref write succeeds before its response or receipt
upload is lost, rerun that same Actions workflow: the exact SHA is idempotent and its green artifact
can be published without a native deployment replay. If test ran before dev evidence was published,
rerun the corresponding test workflow after the dev workflow succeeds. These failures remain visible
in Actions and never gate main merges or stop newer candidates. The canonical tests execute the
real poller, dispatch argv, CLI consumers and historical image/receipt loaders over fake GitHub/native
transports; they establish repository support, not live ref movement or host activation. Existing
#6170/#3347 activation and release gates remain.

After a candidate's `dev` deployment commits, the repository controller runs the fixed post-merge
heavy-test profile once: `qualify-heavy dev <operation-id>` through the same
`yggdrasil-bws-deploy` launcher (#6227; allowlist from #6205). It reads only the committed DEV receipt
and its PG proof, takes no channel lock and touches no channel resource; an operation-owned
network-none container from the admitted image runs the selector's heavy targets against a scratch
depth-1 checkout of the exact candidate SHA, with the host Docker CLI mounted read-only and no socket.
Only a passing heavy result completes the dev verdict, advances its last-green history, and permits
that exact candidate's test deployment. A red/refused result holds this candidate without replay;
later admitted builds proceed to dev. A terminal dev deployment failure dispatches a persisted,
one-time `refused` verdict with reason `dev_deploy_failed`.

Heavy qualification is split between two places (#6815, owner decision 2026-12-12). The full
`tests/deploy` set (about 1900 nodes) does not fit the 3600 s host profile on the DEV guest.

- **Actions, sharded:** `tests/deploy/test_deploy_channel_script.py` and
  `tests/deploy/test_postmerge_dev_test.py` are host-independent script and controller suites.
  `test_ssh_deploy_transport.py`, `test_postmerge_heavy_acceptance.py` and
  `test_postgres_deploy_authority_metadata.py` join them (owner decision 2026-12-13): their
  built-in budgets (0.15 s to 10 s) failed on the loaded 4-core DEV guest with four partitions
  but pass on Actions. The budgets were not raised.
  `test_postgres_deploy_principal_cutover.py` (its boundary runs the real deploy shell under a
  30 s limit) and `test_deploy_channel.py` (one case calls `make`, which the candidate image does
  not ship) join them too (owner decision 2026-12-13). No limit, image content or skip rule changed.
  `.github/workflows/postmerge-deploy-suite.yml` runs them on every push to `main` for that exact
  SHA. It collects once, runs six fixed shards with the same marker and the same 120 s per-test
  watchdog, and finishes with a `Deploy suite verdict` job (`scripts/postmerge_deploy_suite.py`).
  That job passes only when every collected node ran exactly once in its planned shard, with no
  failure and no docker-skip. The shards receive no deployment credentials.
- **Host, `postmerge-heavy.v2`:** `qualify-heavy dev` runs the rest of `tests/deploy`
  (`app.ops.heavy_acceptance.ACTIONS_DEPLOY_SUITE` is excluded, and every other file is covered
  exactly once). The container runs as the image's unprivileged `nobody` user (65534) on a disposable
  checkout owned by that user. It has an exec-capable `/tmp` tmpfs, so scripts written under
  `tmp_path` run as they do in CI. It uses `--timeout-method=signal`, so a test that exceeds 120 s
  fails on its own instead of ending its partition and discarding that partition's evidence.
  The image ships no bytecode, so the container sets `PYTHONPYCACHEPREFIX=/tmp/pycache`. Without
  it, each Python child started by the deploy-script tests recompiled the standard library and the
  dependencies, which measured about 5x slower on DEV.

The controller's heavy step (`scripts/postmerge_dev_test.py :: qualify_candidate`) first requires
the `Deploy suite verdict` job of the single push run for the candidate's exact SHA. A failed run
refuses at once (`deploy_suite_failed`). A missing, pending or unreadable run is polled for at most
`DEPLOY_SUITE_WAIT_SECONDS` and then refused. Only after the suite passes does the host profile run.
TEST therefore needs both results green, and either refusal holds the candidate without replay.
The PG acceptance profile is separate from this split; it has its own Builder System split (#6813).
Activation needs both the DEV deploy root and the Mac controller tooling at a SHA that contains the
split, because the controller accepts only the host receipt for `PROFILE_VERSION`.

Both native runners keep an advisory duration report per run (#6808). Inside the candidate
container, a plugin streams one line per finished node with its setup, call and teardown seconds,
plus the container's CPU count and the host load average at the start and end. Every heavy partition
writes to the same stream. The trusted runner assembles those lines into one bounded JSON file
(`acceptance-durations.v1`, at most 5000 nodes, mode `0600`). It writes the file next to the
removable acceptance tree in the channel's deploy journal directory:
`pg-acceptance/ygg-pg-<channel>-<operation-id>-<hash12>.durations.json` and
`heavy-acceptance/ygg-heavy-<channel>-<operation-id>.durations.json`. The report is kept on a
pass, a failure and an attach deadline. After a deadline it holds the nodes that finished and
`complete: false`. It holds only node IDs, numbers and the fixed outcome `passed`, `failed` or
`deadline`. It has no DSN, password, argv or raw output. It is not part of the receipt, the
envelope or `SELECTION_HASH`, and a missing or unwritable report never changes the verdict.
It is the measurement input for the planned budget check (#6812) and sharding (#6813). The
runner does not prune it.

When the PG acceptance does not pass after its tests started, the runner also keeps a failure
report (`acceptance-failures.v1`, #6829) with the same name and `.failures.json`. It names at most
20 failing tests, each with the phase, a class and the exception type name. The classes are
`assertion`, `error`, `skipped`, `xfail` and `collection`. A test that started and never finished
comes first, with the class that ended the run: `timeout` (the per-test limit, which ends the whole
run), `process_killed`, `profile_deadline` or `process_ended`. The same facts are written to the
deploy journal (`journalctl -t yggdrasil-bws-deploy`). The report has no assertion text or captured
output, and an unusual parameter value is replaced with `[param]`. No report means that the run
failed before its tests started. It is advisory like the duration report. It takes effect only when
both the installed supervisor and the candidate image contain it.

The DEV/TEST native heavy and PG acceptance runners support an optional per-channel memory policy
at `/etc/yggdrasil/bws-deploy/<channel>.acceptance-memory.json`. A missing file preserves existing
execution and emits `acceptance_memory_policy_unconfigured ... isolation=inactive`; no numeric
limit is silently invented. The file must be a single root-owned, mode `0600` regular file and its
JSON object must contain exactly `version: 1` and `heavy`, `pg_db`, `pg_tests` objects. Each profile
object has integer byte values `memory` and `memory_swap`; the latter is the combined RAM-plus-swap
limit, at least `memory`. Each RAM limit is at least 6 MiB; all three RAM limits together must not
exceed the guest's physical RAM because heavy can overlap a later PG run. Each container's
permitted swap is `memory_swap - memory`; their combined swap budgets must also
fit the guest's measured `SwapTotal`. These totals do not reserve RAM or swap for services.
Invalid, unreadable or
unqualified configured policy refuses the affected acceptance run. Configured limits are applied to
the exact disposable containers and checked through Docker before start and after execution; an OOM
or unsuccessful container exit cannot produce a passing result. Missing policy does not change the
normal service containers, Docker daemon defaults or PROD.

Qualify values separately on each guest before creating the optional file. In a coordinated test
window, observe representative complete heavy and PG profiles, including the two concurrent PG
containers and charged tmpfs; retain the operation identity and cgroup-v2 `memory.peak` and
`memory.swap.peak` while each owned container still exists, or explicitly mark a sampled substitute
as an incomplete peak. Measure concurrent service/OS consumption and available RAM, add a justified
margin for variation and overlap, then choose finite values that leave that margin. Recheck actual
Docker `Memory`/`MemorySwap`, successful verdict and service health after activation. If a profile
does not fit, adjust its qualified budget or add capacity; do not reinterpret a killed test as green.
No full-profile peak or live adoption is established by this repository change. Standalone host shell
tests, unrelated containers, daemon/kernel overhead and uncontrolled writers remain outside these
limits, and a sample or individual cgroup limit is not an absolute reservation against global OOM.

The same disposable containers (PG database, PG tests and heavy) are always created with
`--cpu-shares 8192`, so they get CPU before idle product services when the guest is saturated
(#6810). The service containers keep the default weight and are never paused, stopped or
reconfigured. The weight only orders contending work: it is neither a cap nor a reservation, and an
idle gate leaves all CPU to the services. Each runner reads the applied value back through Docker
before start and refuses the run on a mismatch. Docker converts shares to cgroup-v2 `cpu.weight`:
runc 1.3.4 gives 532 against the default 100, while older runc maps small values such as 2048 below
the default. The installed supervisor creates these containers, so the weight takes effect on a
channel only after a source installation that contains it.

The controller dispatches `.github/workflows/post-merge-heavy-tests.yml` once with the bounded
verdict, using the existing Actions read/write, Contents read, Metadata read client only. A durable
intent precedes the heavy run and the dispatch: a crash during the run is conservatively refused,
and an uncertain dispatch is not retried after restart. A failed dispatch never invalidates a local
passing heavy result or stalls later candidates; the workflow's missing-verdict watchdog exposes it.
Legacy terminal test-VM checkpoints are retained without replay. The alert uses "bug: dev verification
is red on main" and reuses an open alert with the legacy heavy-tests title. The VM tooling must
contain `qualify-heavy`. This repository delivery does not activate the host or accept a live channel;
#6170 and #3347 remain the activation/qualification gates. See
`docs/development/TEST_STRATEGY_HOT_PATH.md :: Post-merge heavy tests`.

The repository liveness path (#6222) uses a separate
`.github/workflows/dev-delivery-liveness.yml` dispatch for timestamped heartbeats and terminal dev
verdicts. It requires the existing owner-provisioned repository client to authenticate as the
repository owner (`RasmusTho`), with Actions read/write, Contents read and Metadata read only;
the controller never needs Commit statuses write. The main-branch Actions job checks the actor,
protocol, main ancestry, exact successful build/artifact identity and dev operation before writing
only its two liveness status contexts. Heartbeats rotate hourly, and terminal signals use separate
run queues from heartbeats and heavy verdicts. The checker uses the original observation time, so
queued or replayed signals cannot renew liveness. A terminal verdict retires only earlier admitted
builds; skipped intermediate builds do not stay overdue after newer progress.

These are repository implementation preconditions, not a host-activation receipt. Client
provisioning is tracked in #6170; controller release and live acceptance retain #6227 and #3347's
operator gates. A dispatch failure leaves native
progress running and is exposed by the liveness watchdog; the signal is best effort with bounded
transport retries, not a durable delivery queue.

Install from a clean retained tooling checkout contained in reviewed `main` of
`RasmusTho/agentic-pkm-mvp`, with its own working Python environment and the existing `gh` read
client. Before importing checkout code, the installer requires one credential-free canonical
GitHub URL for each effective fetch/push origin and checks ancestry against freshly fetched main,
independently of local tracking references, replacement objects and legacy graft overlays.
Index hints that could hide working-file changes are refused before checkout imports.
Coordinate the current channel owner before
loading the unit so that an ongoing functional acceptance run keeps its frozen candidate:

```sh
python3 scripts/install_postmerge_controller.py \
  --checkout /absolute/path/to/reviewed-tooling \
  --python /absolute/path/to/reviewed-tooling/.venv/bin/python --enable
```

The installer generates one host-local LaunchAgent with fixed arguments and no credential values.
It uses launchd supervision and the controller's existing private state directory; no personal
paths enter Git. See [Apple's launchd job contract](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html).
Repository support alone does not prove the unit is loaded or the channels are qualified. Record
activation, actual channel digests and functional acceptance on #5675. The PG PR job is retired only
after actual equivalent isolated PG execution passes in both native channels. Non-PG PR checks and
the bounded nightly lane remain; ten-candidate measurement follows activation without gating it.

### Fixed disposable Product web qualification

Run the fixed native qualifier from reviewed native tooling with the existing installed interpreter:

```sh
sudo /opt/yggdrasil/bws-deploy-runtime/bin/python -m app.ops.postgres_deploy_linux \
  qualify-web test <committed-native-operation-uuid>
```

The only alternate channel is `dev`. The caller supplies no SHA, image, command, profile, vault,
model path or ingress override. The qualifier re-reads the current committed PG receipt and its
exact immutable request under the existing native channel lock, then uses that admitted SHA/digest
and exact Git resources. It starts the actual baked API/UI in a disposable network-none namespace
sharing only its own tmpfs PostgreSQL server. API/UI/CalDAV ingress is loopback inside that namespace;
no browser or candidate process receives a host socket or a persistent channel resource.

Browser resources are finite read-only operation snapshots from the existing
`/opt/yggdrasil/bws-deploy-runtime` package/browser inventory, including its Python 3.12 ABI,
platform and pinned package identities. TTS snapshots copy only the selected Piper
`sv_SE-lisa-medium` ONNX/config and Kokoro `kokoro-v1.0.int8.onnx`/`voices-v1.0.bin` from the enabled
channel's already-governed `TTS_HOST_ROOT`. The original private env file, model/cache/log root and
supervisor runtime are never mounted. Source ownership/hashes and snapshot hashes are checked at
start and end; the candidate must actually launch Chromium and resolve the real local voices.
No dependency/model installation or fallback is performed. Missing payloads, incompatible ABI/OS
libraries or unavailable selected Product integrations are recovery facts for their existing
owners, not evidence that a pilot passed.
The fresh qualification retains channel admission until worker cleanup is confirmed; its older
committed PG receipt cannot release that admission on unknown cleanup or no result. Retirement
reuses the exact directory/owner-inode and held-flock reconciliation seam with matching operation
and quiescence readback. Foreign replacement stays untouched; same-operation recovery owns retry.
This changes only the fixed web caller, preserving ordinary PG/Karakeep lock-retirement defaults.

The fixed API child `app.api.native_web_qualification` uses the canonical producers and normal
guards before startup, including its own in-process memory queue. This interaction-layer
composition supplies that queue and the existing capture formatter to the lower-layer fixture and
observer, preserving forward-only imports. Its transient identity probe and two fixed guarded
synthetic source faults belong only to that disposable qualification. They are not a Product controller or a new
channel authority. A fixed hook grants one exact declared source version; the normal request must
still match its pre-write bytes, and the actual acknowledgement/original receipt must match the
exact permitted post-write bytes. The retained original pilot acknowledgement is bound to that
observed response. The Daily helper creates actual current-day sources before the native monthly
decision append, using its original relative fixture marker interface. Its all-vault inventory
retains only the two declared Deep-owned notes at their acknowledged versions; immutable sources
remain hash-bound and all Daily-owned sources must be restored. Unrelated drift is refused.
The fixed serial order is Daily then Deep. Native startup/end observes the actual UI health and
baked resources without root/workspace navigation. The first admitted normal API first-contact
must bind current-day absence to the canonical generated note; subsequent UI/first-contact and
fixed scheduled replay calls require its acknowledged version and write nothing. The scheduled
hook runs the existing configured-hour producer in the same API process only after presence is
proved. Each original source-fault slot owns exactly one fixed Moment CAS and one existing
guarded same-day regeneration CAS, with actual receipts and measured versions. An additional
source/note version check at the normal guard seam preserves the default guard and prevents a
late CAS-token read from absorbing drift. Original budgets/outcomes remain; final source bytes
and the healthy generated-note version must be restored. The observer advertises the exact
subcounts before reservation; missing support is a refusal, not an alternate wrapper writer.
The outer result consumer also requires complete contact/source/derived hashes, seed-anchored
Moment restoration and the healthy/degraded/restored note lineage. Agreement between the original
report and observer cannot supply a missing hash or admit a foreign replay version.
The finite wrappers retain their original reports/trace/JUnit under private
`native-web-results/` beside the existing journal, with separate web evidence. Cleanup re-reads
exact container IDs and matching operation/generation labels and the external owner marker before
removal. Foreign resources are preserved. Abrupt interruption can be retried only through the
existing inode/flock channel-lock reconciliation, same committed request and exact owned cleanup;
unknown cleanup stays unknown.

This result cannot replace PG gates, a deployment receipt, current long-lived channel health or
production eligibility. The existing native PG contract is unchanged. Live browser/audio/source
qualification and complete #5958/#5959 scenario execution are post-merge parent evidence on
#2443/#3314; code/test success alone makes no supported live deployment or parent all-PASS claim.
See [CI Roles](../TESTING.md#ci-roles) for the fixed wrapper/fixture proof boundary and
[Local-First TTS](../../companion-ui/docs/LOCAL_FIRST_TTS_CONTRACT.md) for selected voice semantics.
Historical Mac mini paths in that TTS contract do not override the current TARS native deployment
and its governed runtime-env binding.

The fixed TEST-only journaling extension is separate from the two web pilots:

```sh
sudo /opt/yggdrasil/bws-deploy-runtime/bin/python -m app.ops.postgres_deploy_linux \
  qualify-journaling test <committed-native-operation-uuid>
```

The exact current committed request, mandatory PG proof and admitted SHA/digest are prerequisites.
No other channel or caller-controlled command, profile, selector, path, provider or budget is
admitted. The canonical disposable source producers and exact #5988 wrapper run from the admitted
image without a host Product overlay or deterministic conftests. Actual Product model access uses
the existing protected four-key `/etc/yggdrasil/model-access/runtime.env` and existing mTLS
certificates; it provisions no account, model or credential. Unsupported/public/DNS endpoints,
missing references or actual provider failure refuse. A bounded native TLS byte relay makes only
the selected private IPv4 endpoint reachable on disposable loopback while preserving the Product
endpoint/model/TLS identity and network-none containment. There is no host socket or arbitrary
candidate egress. Each certificate snapshot is private, readonly and operation-owned.
The alias is bound through the exact owned Docker namespace descriptor/inode rather than a PID
pathname. Canonical settings compilation/ingestion precedes model admission. Actual model calls,
including both drafts, must have successful remote preflight/responses and undegraded cognition;
a preflight flag or usable provider-failure collation cannot produce qualified PASS.

All ten original scenarios, finite observed Product effects, synthetic-actor candidate identity,
guarded receipt and unchanged accepted-primary bytes must pass. Complete original report/JUnit
artifacts are retained privately outside the vault under `native-journaling-results/`; the separate
terminal receipt records operation/generation/source/image, fixture/actor, wrapper and hashes,
bounded transport and exact cleanup. Partial evidence or drift is a refusal, never acceptance.
Unknown cleanup retains admission; recover through the same-operation inode/flock seam, preserving
foreign resources and re-reading exact owned IDs before cleanup and a fresh generation. This
does not rewrite `postmerge-pg.v1`, `native-web-pilots.v1`, Daily/Deep reports or channel health.
The original guarded review outbox is retained alongside report/JUnit and receipt-hash-bound.
Terminal evidence uses complete/fsynced atomic no-overwrite publication; publication failure
leaves no consumable PASS artifact. Complete owner-preparing proofs recover the exact prior
generation across pre-rename crashes. Unknown relay worker exit remains unknown cleanup even
after container removal, preserving admission for same-operation recovery. Journaling refusals
have independent profile and cleanup attribution.
An exact operation/generation-bound private relay proof records Linux boot/PID/start-time before
listener effects. Interrupted teardown and fresh-runner retries preserve admission while that
native owner remains live or unknown; only proved departure permits recovery, never a PID kill.
Deadline exhaustion cannot accept late PASS logs. Terminal publication owns durable interruption
invalidation and has no fallible sync or temporary cleanup after its acknowledgement.
The existing shared channel-lock owner inode also records the fixed qualifier/profile before
effects. Unknown cleanup can be retried only by that same profile; the other qualifier and generic
deployment recovery cannot retire its admission. Legacy empty-owner recovery proves opposite-profile
resource absence under the inode/flock before adoption, and never adopts a fresh replacement inode.
Foreign, mismatched or partial owner bytes refuse without mutation.

Repository delivery proves this mechanism only. The parent #3347 owner must invoke it after merge
against the admitted TEST image and post the redaction-safe all-PASS or attributable refusal
receipt there. Only actual all-PASS permits the still-gated delivered-capability owner-doc
promotion and closure of #3347; this slice does neither acceptance nor production promotion.
See [Testing](../TESTING.md#fixed-disposable-product-web-qualification) for evidence meaning.

### PR validation is not artifact publication (current policy)

The `App Image Build` GitHub workflow has two deliberately different paths:

- A pull-request run builds an `linux/amd64` image in the ephemeral CI runner, verifies its baked
  `/version` identity, and uses `push: false`. It does **not** log in to GHCR and it leaves no
  pullable candidate image behind.
- A push to `main` builds and publishes the multi-architecture SHA-tagged GHCR image. That is the
  normal registry-artifact path.

The declared CI image pulls use these explicit `mirror.gcr.io` references. Each digest was verified
against the corresponding upstream Docker Hub content before adoption; the application retains its
established Python index digest in both stages.

| Pull surface | Exact image reference |
| --- | --- |
| Application Python stages | `mirror.gcr.io/library/python:3.12-slim@sha256:c3d81d25b3154142b0b42eb1e61300024426268edeb5b5a26dd7ddf64d9daf28` |
| BuilderOps Python base | `mirror.gcr.io/library/python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1` |
| Native acceptance pgvector service | `mirror.gcr.io/pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a` |
| BuilderOps PostgreSQL base | `mirror.gcr.io/library/postgres:16-bookworm@sha256:0ea6700a3b4f0ae6ce746519073558aed4d88a79d8d07622a9a644946c7319c4` |
| Both Buildx driver images | `mirror.gcr.io/moby/buildkit@sha256:cec9f139f45e93c5c69c60f8b07cfad9f43f4ef6b6a6cd917527fea5ff2e3dea` |
| Both QEMU helper images | `mirror.gcr.io/tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0` |

Buildx receives its image through `driver-opts: image=...`; QEMU receives its `image` input.
The acceptance service uses its exact image inside the native operation, and each Dockerfile declares its base directly.
A cache miss or pull error fails the affected job: these references add no authentication or Hub
fallback. Google documents daemon-configured cache use and may evict cached content, so this direct
source recovery has no permanent availability guarantee.
See [Google's cache contract](https://docs.cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images)
and [Docker's BuildKit image input](https://docs.docker.com/build/ci/github-actions/configure-builder/).
Successful registry metadata reads establish content identity and observed availability only.
Acceptance still requires successful PG execution, image builds and the existing runtime/TTS probes
on the current PR head; those results establish no live deployment.

Nightly integration runs are test execution, not a third artifact-publication path. A green PR
image check therefore proves that the Dockerfile builds and that the runner-local image reports the
expected identity; it does not prove that a mac-mini channel can pull or run that PR SHA.

Normal PR publication must not change this boundary. In particular, an agent opening or updating an
ordinary PR must not add a registry push, change a channel image pin, restart a channel, or treat a
locally built image as live-channel evidence just to obtain a UAT receipt. Publishing an image and
deploying an image are separate actions: neither follows from opening a PR.

If exact-SHA live UAT is required before merge, first identify the selected channel's execution mode.
The current checkout-mode test channel can be started from the exact isolated PR worktree with the
explicit `APP_CODE_BIND_COMPOSE=docker-compose.app-bind.yml` overlay while retaining its real
test-channel vault and configuration. That is valid live-channel UAT evidence when the receipt names
the worktree SHA and the selected channel; it neither publishes an image nor changes a channel pin.

A channel already running in pinned-image mode instead requires the candidate tag to exist in GHCR.
When that artifact is absent, record the UAT as blocked with the exact missing tag and command
result; do not broaden the ordinary PR workflow as a workaround. A separately approved, manually
initiated candidate-artifact flow may later publish a named SHA for selected UAT; it must return the
SHA/digest receipt and must not mutate any channel. Channel deployment remains governed by the
promotion and deploy workflows below. This boundary was made explicit after the SETTINGS-01
verification of PR #3517.

1. **Build (CI, S2).** On the appropriate trigger, CI builds the app image from the repo `Dockerfile` and tags it with the immutable commit SHA: `ghcr.io/<owner>/pkm-app:<full-or-short-sha>`. The build injects `VCS_REF`/`BUILT_AT` build-args (already wired in `docker-compose.yaml` and the `Makefile` for local builds; CI mirrors this) so the image's `/version` reports its own SHA.
2. **Registry and artifact identity (S3).** The SHA-tagged image is pushed to a container registry — **GHCR** (`ghcr.io`) is the chosen registry (already the GitHub-native default for this repo's tooling). Byte-identity claims are only truthful once the registry enforces digest pinning or explicit SHA-tag immutability; until then, the channel pin is just a pointer to the intended image artifact, not proof that the registry cannot be retagged.
3. **Per-channel pinned tag.** Each channel records exactly one image tag it is allowed to run (a per-channel deploy-pin file, e.g. `config/deploy/<env>.env` carrying `APP_IMAGE_TAG=<sha>`). Compose runs that pinned tag instead of building locally; the base `image:` reference becomes `ghcr.io/<owner>/pkm-app:${APP_IMAGE_TAG}` and the `./:/app` bind-mount is dropped for app code (vault-selection mounts stay).
4. **Promotion = tag bump + recreate.** Promoting a commit to a channel means updating that channel's pin to the already-built SHA tag and recreating the channel's containers + gateway against it. **No rebuild at promotion time** — the artifact is identical to what was tested. This is the physical mechanism beneath the promotion-plan/`stable`-ref contract in `docs/RELEASE_CHANNELS/README.md`: that document decides *which* SHA is allowed to be promoted and what migration/rollback semantics apply; this document decides *how* the promotion is physically applied (bump pin → recreate → health-gate).

**Identity invariant.** The image bytes for a given SHA are identical in `dev`, `test`, and `prod`. A channel never builds its own variant. Divergence between channels is expressed only through `.env.<env>` / compose env, mounted data (vault, DB volume), and ports.

`app.release_channels.channel_manifest` now provides the side-effect-free STARTUP-02 render boundary
for that identity. Promotion mode requires the manifest's exact image-index and platform digests,
requires every rendered service image to use `repository@sha256:...`, and refuses build directives,
source binds over `/app`, broad writable `/Users` or `/Volumes` mounts, and unresolved interpolation
fallbacks. Before rendering, it validates the complete frozen manifest, including the channel-bound
Compose project, gateway identity, and secret references. The render also requires exact database,
vault, config, and migration identity bindings
through the Compose `x-startup-identities` extension. Its promotion-mode graph contains only fixed
`api` and `database` service roles and field shapes; its complete volume set is exactly the
manifest's database and vault named volumes, mounted once on the role-specific protected targets
with a bounded mount shape. Host binds, additional services or named volumes, unknown mount
fields/options, other mount targets, runtime command, environment, env-file, label, config,
credential, and inline-secret surfaces are refused before they can enter the Compose hash or
output. Local-source mode accepts the explicit source overlay without promotion-only identity
extensions, records source SHA plus dirty state, and is
permanently `promotion_eligible=false`; its render cannot be admitted as a promotion candidate.
Candidate admission revalidates the rendered Compose against an independently supplied manifest,
so recomputing caller-controlled hashes cannot substitute another repository or resource binding.
This renderer does not publish an image, move a pin, restart a channel, or prove that a live host
runs the digest.

**Supersedes the bind-mount.** Once a channel runs a pinned image, a `git checkout`/`git pull` in the host tree no longer changes that channel's running code — by design. Deploying new code to a channel means building a new image, pushing it, bumping the pin, and recreating. The "pull without restart serves stale code" failure mode disappears because there is no live code mount to go stale.

## Root-owned image bake vs. host-uid-remapped runtime user (#2991, #3047)

Every channel's `api`/`worker`/`watcher`/`heimdal-capture-watch` service runs as `user: "${LOCAL_UID:-0}:${LOCAL_GID:-0}"` (`docker-compose.yaml`), populated from the host user via `scripts/export_runtime_env.sh` — not as `root`, and not as a fixed container uid. The image itself is built as `root` (`Dockerfile` has no `USER` directive), so every path `COPY . .` creates, and every directory that exists in the repo tree at build time, is `root:root`-owned in the resulting image.

For pinned channel deployments, `scripts/deploy_channel.sh` reads only the numeric `LOCAL_UID` and `LOCAL_GID` fields from the selected governed runtime env and exports them before its first Compose call. This gives Compose interpolation (including each service's `user:`) and `instance-state-init` the same process identity. The runtime env remains a service `env_file`, not Compose's CLI `--env-file`, so its DSNs and other runtime values are not interpolated into the deployment model. BWS deployments stop before pin or Docker mutation when the governed identity is missing, duplicated, malformed, or outside the supported UID/GID range; local use without a generated runtime env retains its host-identity fallback.

The systemd BWS deployment service runs as root to use its encrypted credentials and control Docker. Root is the deployment supervisor; host-global instance-ownership state remains owned by the validated `LOCAL_UID`/`LOCAL_GID`. The ownership directory stays canonical and mode `0700`. Its ledger lock, any recovery of a journaled key rotation, and ledger reads that produce deployment evidence run under that runtime identity, so ledger files remain private and runtime-owned. Host-produced MVR-05 fence plans are atomically delivered with mode `0600` and runtime ownership before the runtime one-shot reads them. New settings-rebind floor receipts are written with mode `0600` and runtime ownership; the root rollback guard also accepts an older private receipt that the previous supervisor wrote as `root:root`. An existing ownership directory with an unexpected owner is rejected before permissions or ownership are changed.

This is a structural mismatch: any code path that lazily creates a directory under `/app` at first use (`Path(...).mkdir(parents=True, exist_ok=True)`) fails with `PermissionError` under the non-root runtime uid unless that directory was pre-created **and** made writable by all uids at build time. Two runtime-writable surfaces have needed this treatment so far:

- **`/app/tmp`** — the shared scratch/heartbeat/outbox surface (#2991), also backed at runtime by the `runtime-tmp` named volume mounted into api/worker/watcher (mount does not imply ownership by itself; the Dockerfile still pre-creates and chmods the mount point so a fresh, unmounted `/app/tmp` — e.g. bare-metal or a container without the volume — is also writable).
- **`/app/runtime`** — the parent of every `runtime/<subdir>/...` receipt/state path defaulted by `app/**` modules (ask synthesis, expansion-gate, agent-memory, relevance, builderops, dispatcher, orientation, panel, proposals — `git grep 'Path("runtime/'`). None of these subdirectories are tracked in git (`.gitignore` lines 51-65), so `/app/runtime` does not exist in the image at all until first write; without the fix it fails the **first** `POST /api/ask` (or any other receipt-emitting request) on every freshly recreated container with `PermissionError: runtime/activation/ask_synthesis_receipts.jsonl` (#3047).

The root `instance-state-init` one-shot also migrates a stale root-owned regular
`/app/tmp/watcher_heartbeat.json` on the shared runtime volume to the declared runtime
UID/GID. It atomically publishes a preserved copy from private staging and refuses
unsafe links, unexpected owners, or a source detected changing. The test overlay mounts the
same volume at `/app/tmp-test`. Custom heartbeat paths are outside this migration.

**Contract:** the `Dockerfile` bakes each such surface with `RUN mkdir -p /app/<path> && chmod 1777 /app/<path>` immediately after `COPY . .`. `chmod 1777` (world rwx + sticky bit) makes the directory writable and traversable by any uid while still preventing one uid from deleting another's files — the same property `/tmp` relies on system-wide. This is the general chokepoint for the defect class: a new root-owned runtime-writable path gets its own `mkdir -p && chmod 1777` line at that Dockerfile location rather than a bespoke per-module workaround. It applies identically to `dev`/`test`/`prod` because the image is byte-identical across channels (see the identity invariant above) — there is no per-channel variant of this fix.

## Gateways as managed units

Companion UI gateways must become **managed units** with deterministic recreate-on-deploy and restart-on-failure, retiring the ad-hoc `nohup`/shell-history launch.

Current reality: `scripts/lib/companion_ui_startup.sh` launches the gateway with `nohup … &`, writes a PID file, and curls `/healthz` to confirm liveness — but nothing supervises or restarts the process, and the launch lives in script + shell history rather than a declared unit. The dev/test gateways run `companion_ui.workspace.serve_dev_page`; prod runs `companion_ui.workspace.serve_production_page`; both render through `render_index_html`, so this is a deployment/supervision change, not a UI-behavior change.

Target contract (S4):
- **One declared unit per channel gateway.** Either containerize the gateway in the channel's compose project, or declare a `launchd` unit per channel. The unit owns host/port (`HOST`, `PORT`) and the API base URL (`COMPANION_API_BASE_URL`) exactly as the current startup script passes them. The production unit also carries the separate external host-publish declaration `COMPANION_UI_BIND_HOST`; its inside-container listener is not exposure authority.
- **Recreate-on-deploy.** A deploy recreates the gateway unit so it picks up the deployed image/code, in lockstep with the API recreate — never a half-deployed state where the API is new and the gateway is old.
- **Restart-on-failure.** The unit restarts the gateway if it exits (compose `restart: unless-stopped`, matching the API/db/worker services in `docker-compose.yaml`, or the `launchd` `KeepAlive` equivalent). A crashed gateway must come back without a human.
- **Source-of-truth.** The unit definition is committed; there is no "remember the nohup command" step. The per-channel wrappers (`start_niflheim_ui.sh` / `start_bifrost_ui.sh` / `start_midgard_ui.sh`) and doctor scripts are reconciled to invoke the managed unit rather than `nohup`.

The prod gateway keeps its safe default posture (`prod-ui` does not auto-start watchers/workers; write/automation-capable startup stays behind `PROD_UI_ENABLE_AUTOMATION=1`).

The managed Compose gateway forwards `COMPANION_API_TIMEOUT_SECONDS` to the UI's
general runtime client. The base default is `2.0` seconds; DEV and TEST overlays
explicitly set `30.0` seconds for workspace reads. Capture has its own optional
`COMPANION_CAPTURE_TIMEOUT_SECONDS` selector; DEV and TEST default it to `120.0`
seconds, separately from read and ASK timing. An unset selector retains the general
client budget; configured values are finite and bounded to 0.25–180 seconds. ASK uses
its separate `COMPANION_ASK_TIMEOUT_SECONDS` budget (default `120.0` seconds).
Production keeps the base environment setting until an operator authorizes a
configuration change through the deployment gate; its distinct production
entrypoint retains its existing client default and does not consume this selector.

The outer Compose `/healthz` probe is a separate liveness budget from those inner
runtime, capture, and ASK client budgets. The base and PROD effective healthcheck
remain at a 2-second urllib request deadline and 3-second Docker timeout; DEV and
TEST overlays use a finite 5-second urllib deadline and 7-second Docker timeout to
admit normal deep-readiness latency without weakening the active `/healthz` →
`/api/health` readiness producer or changing production authority. These committed
defaults describe configuration only; they do not claim a live installation.

Channel qualification must inspect the effective gateway environment and prove
the intended running image/SHA, a real note body, and a capture's matching runtime
acknowledgement and persisted material. `/healthz` alone establishes liveness.
A transport timeout can occur after the runtime has written a capture: reconcile
the material and receipt before deciding whether to retry. The gateway never
replays the write or converts a timeout into success; a reported post-write
acknowledgement failure remains `not_acknowledged`.

Native TEST qualification must verify that the configured watcher scope actually
matches its initialized source material. A scope restricted to an absent capture
inbox cannot acknowledge a settings rebind merely because other notes exist outside
that scope. Use the existing vault-wide scope when that is the intended channel
policy; preserve zero-match degradation and complete selection through the normal
producer. Model qualification must inspect the selected route and no-inference
preflight, then prove real generation; a process-level mock default or catalog alone
does not establish a usable answer path.

## Deploy procedure

The deploy procedure is the same shape for every channel; only the pin target and the migration-ack posture differ (`prod` is the strictest). It assumes the build-once/promote model above.

Channel pins are read as logical dotenv records. Lines inside a quoted multiline
value cannot declare a listener, legacy settings path, image, activation scope,
or runtime file. Deployment rejects malformed quoted records and ambiguous
protected declarations before changing the pin or invoking Compose. Pin updates
preserve unrelated records, including their quoted continuations. The same
record boundaries apply when resolving the channel file for deploy preflights.
Explicit environment overrides retain their existing precedence.

The DEV and TEST channel overlays configure Docker's `json-file` driver with a
`50m` maximum file size and three files for each base Compose service. The
post-merge PG and heavy acceptance runners apply the same policy to their own
disposable containers. This finite retention discards older container logs;
preserve any required diagnostics through the normal evidence workflow before
they rotate. Docker applies the settings when a container is created: existing
containers retain their previous settings until a separately authorized,
controlled recreation. This describes repository configuration, not live
adoption. It does not cover standalone rerun containers, separate Karakeep or
scalar-rollback-only services, application-owned files, or accumulated images.
The PROD configuration and Docker daemon defaults are unchanged.

### Explicit native principal cutover (DEV/TEST)

The native BWS host entrypoint accepts `--principal-cutover` for an explicitly initiated
DEV or TEST deployment with an exact commit SHA, immutable `--image-digest`, and
`--existing-secrets-only`. For example, after the native owner has separately admitted the
candidate, installed tooling, selected state and effect window:

```sh
python -m app.ops.postgres_deploy_host dev <exact-40-character-sha> \
  --image-digest sha256:<exact-image-index-digest> --existing-secrets-only \
  --operation-id <fresh-operation-uuid> --principal-cutover --automatic
```

`--automatic` is optional here: it runs the PG profile, not the separate required controller heavy gate after the committed DEV receipt. Both verification stages use this
same activation, SHA, digest and operation, without requesting a second activation. It does
not authorize unattended principal migration: the postmerge producer remains unchanged and
does not supply `--principal-cutover`. Neither DEV nor TEST inherits PROD's forward-only
acknowledgement merely because a migration is classified forward-only. The automatic profile
still rejects that acknowledgement, bootstrap and PROD.

The boolean is default-off and omitted from default/legacy serialized payloads. The host
controller and native supervisor retain the opt-in in the exact durable deployment request;
consumer selection cannot drop it, and changing it under the same operation ID refuses.
Older closed request receivers reject the unsupported field. Upgrade/qualify the receiver
before admission; do not reinterpret or rewrite an already accepted request.
The native environment discards ambient `MVR03_PRINCIPAL_CUTOVER`, including installed runtime
environment input, and sets `1` only on the actual activation child for the bound request.
The ordinary wrapper still runs `inherited_worker_guard`: the held owner descriptor/inode/flock,
activating journal, candidate, runtime/secret and consumer bindings remain mandatory. Prefixing
the supervisor or directly invoking the shell option does not supply this native admission.

The option cannot combine with PROD, bootstrap, MVR-01C authority cutover, promotion or source
recovery/persistence modes, and adds no principal/credential/root/identity input. It invokes the
existing [MVR-03 principal cutover](#minimum-runtime-principal-floor-mvr-03-shipped) inside its stopped-consumer lease,
twice-proved complete writer inventory and Product floor transaction. The channel-pinned
listener posture and server-derived authentication remain unchanged. Only its authenticated
clean pre-role failure receipt can compensate a newly advanced floor and release that stopped
window; ambiguous or post-role failures retain the restart fence. A lost native activation
result stays pending: process loss or later quiescence is not proof of a clean cutover and
cannot authorize recovery replay. Terminal requests return retained evidence without repeating
the effect. Inspect and repair the existing governed state before any fresh operation; never
delete the lease, rewrite the request or clear the compatibility floor to force a retry.

These are repository-supported request and failure contracts, not proof of installed host
convergence, live principal/floor mutation, native source/client acceptance or same-image TEST
acceptance. Those require the native owner's separate exact-candidate review and effect
admission. The existing MVR-03 rollback/floor authority below, release-channel promotion policy
and security exposure boundaries remain in force.

### Native source preflight and recovery

DEV, TEST and PROD use the same root-owned files and modes. The fixed BWS launcher
and `scripts/deploy_channel.sh` are executable at `0755`. The two sourced readers,
`scripts/lib/deploy_channel_compose.sh` and `scripts/lib/instance_state_deployment.sh`,
are existing application-root files at `0644`. The authenticated source
transaction backs up, installs and verifies changed readers through the same handle
with the same compensation rules. It omits unchanged readers and refuses missing,
unsafe or wrong-mode readers before backup or service effects.

The launcher, admission check and transaction require a clean Git checkout for
the base Compose file and all three channel overlays. The full-source manifest
can replace only the base file and the selected channel's overlay, alongside
the common tooling. Both Compose targets must already be regular, singly linked,
root-owned files at `0644`. The installer rechecks their identities before replacement.
The generic installer has no permission to replace `docker-compose.prod.yml`.

The internal read-only source preflight also supports PROD. It checks the retained
[host configuration](../runbooks/RUNBOOK_TARS_PLATFORM.md#native-channel-host-configuration),
terminal journal and bound request, writer census and Compose inputs. The current
pin must match the last good deployment receipt. For a committed deployment both
must also match the journal's revision and image digest. After a failed or aborted
deployment an advanced pin must first be reconciled through the deployment recovery
procedure. The proposed source revision and image are checked separately.
This path grants no image pull, service change or source activation.

All three channels take the global shared lock before importing replaceable code.
Ordinary startup checks the persistent owners and keeps that lock until the listener
is ready. Ordinary calls, including deployment recovery, hold shared reservations
through their work. Karakeep deploy and boot workers take their own reservation
before starting and keep it through channel lock cleanup, even after a pending
reply. An exclusive installer or an unresolved owner blocks admission.
Only the live exclusive installer can grant a one-use start for its own operation.
In PROD the permit binds the complete owner, including its approval digest, and the
launcher checks the candidate caller and consumes that permit before importing code.

During source replacement, `ExecStopPost` exits before importing application code.
For ordinary cleanup it releases the import lock, probes for other holders, then
rechecks ownership under the caller reservation held through cleanup. PROD keeps
the global lock exclusive during this check and cleanup so another reader cannot
enter after the probe. Its channel lock stays shared and it cannot claim an
installation. A busy lock, missing or untrusted state, or an unresolved operation
makes the hook skip cleanup without creating lock files. A later stop can clean up once the locks
and terminal evidence pass and the usual consumer and quiescence checks succeed.

The direct PROD `source-installation` RPC requires a verified launcher from the
exact clean candidate checkout and an already cached, revision-matched image.
The installed generation must already protect startup and stop-hook cleanup
across all three channels (#7032). The installer checks the deployed startup and
cleanup handlers. It recognizes the paired launcher and admission module from
#7032 or #7059, or the approved candidate's launcher behavior and admission
module bytes. An unmatched bootstrap requires independent qualification.
The caller checks the
[production promotion gates](../RELEASE_CHANNELS/README.md#repository-promotion-support-and-live-acceptance)
through `authorize_promotion` in the deploy phase before creating an owner and
again before backup. This verifies the approved plan, stable merge, TEST
qualification and signed functional PASS for the exact revision and image.
Deployment still runs its own promotion and migration checks. Release approval
alone grants no permission to replace a service. Under the exclusive global lock
the installer checks that no earlier deployment still holds the channel. If it
does, ordinary deployment recovery remains available and no source owner is created.

The host operator supplies two separate private records under
`/etc/yggdrasil/bws-deploy`. Both require `channel` set to `prod`, a named
`operator` and an active validity interval from `valid_from` (inclusive) to
`valid_until` (exclusive) in integer Unix seconds. The records, `prod.json`
and the plan must be root-owned, singly linked regular files at `0600` under
protected directories. The installer refuses symlinks. No RPC field supplies
these permissions.

- `prod.source-qualification.json` uses schema `bws-prod-source-qualification.v1`.
  It identifies the qualified `source-installation-and-recovery.v1` procedure,
  host node name, candidate SHA and SHA-256 digests of the channel configuration
  and currently installed launcher.
- `prod.source-installation.json` uses schema `bws-prod-source-installation.v1`.
  It approves the action, unique operation ID, candidate SHA, image digest and
  bundle name. It binds the qualification bytes, absolute promotion plan path
  and bytes, approved plan digest, release operator, stable SHA and functional
  receipt ID. The installer rechecks the local records before staging, stopping,
  applying source and starting. Replacing an approval cannot extend an operation.

The terminal receipt binds the exact PROD owner, including the host name,
configuration digest and identities of the application root and deployment lock
parent. Recovery must verify that same location even after the operator records
expire or are removed. A missing lock in a different root cannot release a hold.
After a successful installation,
verified restoration or proven pre-stop refusal, the installer retires the channel
lock and saves the private owner alongside the receipt before emptying the active
slot. Both launcher generations can then resume ordinary calls. An unproved stop or
restoration retains the hold. A restored launcher with different bytes cannot
authorize an old PROD restart. Use `source-installation-reconcile` only from
the exact verified checkout and for the original operation, revision, digest and
bundle. A missing PROD receipt remains unresolved. Recovery never reuses a grant
to repeat an installation, start a service or apply files.

Repository tests use synthetic approvals and temporary roots. Live host,
supervisor replacement and recovery qualification and explicit operator approval
remain separate prerequisites. No live PROD qualification is claimed.

The native deployment request supports an explicit DEV/TEST-only
`--activation-scope text-capture` on the existing automatic, existing-secrets-only
host command. The default is `full`; its retained request representation and
semantic readiness requirements are unchanged. Unknown scopes, PROD, bootstrap,
authority/principal cutover, source-repair operations, and same-operation scope
changes refuse. This is source support for a separately authorized operation;
it grants no installation, credential, DB, service or deployment authority.

Scope travels in `DeployPlan` through host serialization, supervisor admission,
the private immutable request/journal, worker argv, the inherited worker guard,
the channel pin and the API-only Compose override. Ambient scope variables cannot
opt a deployment into it. The worker and shell refuse propagation disagreement;
an unknown, empty or duplicate active pin scope refuses. A full deployment clears
the text pin, and the previous pin preserves scope for governed rollback. The API
factory also rejects an unknown scope and text scope outside DEV/TEST, including
the ordinary default-to-PROD environment posture.
The text source-bootstrap selector is explicitly `dev|test:<SHA>:text-capture`.
It must agree with runtime scope. Older images reject that strict selector before
API migration/bootstrap, source replay or runtime entry; an environment variable
alone never asks an older bootstrap to perform a relaxed deployment. Full retains
the existing `channel:<SHA>` selector.

For a first install where the separate control-source root has neither the `app`
nor `scripts` package, the captured control inventory may be empty. The installer
still reopens that root and compares its filesystem identity and complete source
inventory with the snapshot. It omits control writes only when that captured
inventory is empty; a changed root or a newly appearing control source refuses.
After caller-source validation and immediately before backup, old-kernel lifecycle
qualification also accepts this shape only when the fixed control-root identity
still matches and both loader packages remain absent at every repeated configuration
check. With no control hint, the existing checks are unchanged. The additional
supported format is exactly one byte-preserved typed `PATH=` assignment with at
most 16 distinct canonical absolute components (at most 32 components per path),
including the fixed control root or its descendants. Empty, relative, traversing,
duplicate or unsupported hints refuse. EnvironmentFiles, ambient environment
imports and unsupported mount/root/namespace overrides must be absent. Unit
drop-ins are absent except for the finite preserved-input profile below. Both OLD and proposed launchers remain free of control hints; the absolute
launcher/interpreter, loaded-source provenance and writer/quiescence gates remain
independently mandatory. Complete Environment bytes and ordering are bound into
the private lifecycle/generation projection; child runtime-bin prepending is unchanged.

The captured-empty PATH branch also accepts up to four ordered selected `.conf` files in
`/etc/systemd/system/yggdrasil-bws-deploy@<dev|test|prod>.service.d/` or the corresponding
`yggdrasil-bws-deploy@.service.d/` template directory. Each non-hidden ASCII basename
is selected by grammar (at most 80 characters), with no guessed name or historical
author requirement. The protected root-owned no-follow chain must end in a regular,
singly linked, non-executable file of at most 4096 bytes; the whole vector has one
4096-byte accepted ceiling. Each PATH file's entire syntax is two
newline-terminated lines: `[Service]` and `Environment=PATH=<value>`, optionally with
one pair of double quotes around the complete assignment. PATH retains the above
component bounds and admits only ASCII letters, digits, underscore, dot, slash,
colon, plus and hyphen; whitespace, expansion, escaping, continuation, resets,
extra directives and sections refuse. Only these selected files are read; no other
configuration content or directory content census is needed. Their bytes and original
order are preserved. Duplicate paths/basenames, aliased identities, unsupported members
or subsets refuse. All metadata and declared sizes are validated before content reads;
one remaining-total budget plus a sentinel bounds returned bytes to 4097 per walk,
including refusal.

Every parsed PATH assignment must exactly equal the sole typed loaded Environment PATH
value. For PROD only, the same vector may additionally contain one protected
instance file with the same two-line syntax assigning `INSTANCE_OWNERSHIP_HOST_STATE_DIR`
instead of PATH. An explicit override requires this file, a PATH file and exact agreement
with both the single typed loaded assignment and the installer's environment used for
native ledger checks. The directory must be absolute with nonempty ASCII components
using letters, digits, dot, underscore, plus or hyphen, excluding `.` and `..`.
The override is refused in a shared template, on another topology or when duplicated.
All original file, count, byte and revalidation limits include this input. The unit
and these drop-ins are never edited. See [controlled PROD adoption](../runbooks/RUNBOOK_TARS_PLATFORM.md#adopting-the-shared-prod-source-installer).

The existing namespace, exec, environment-import, root and trigger guards
remain mandatory. Additional typed evidence must show `NeedDaemonReload=false`,
`StandardOutput=StandardError=null`, `UMask=0077`, empty `LoadCredential`, and the
canonical encrypted-credential metadata pair `bws-machine-account-token` to
`/var/lib/yggdrasil/bws-tokens/<channel>/current`. Credential payloads, SetCredential
properties and credential files are never read. The complete file version/content vector,
PATH and these effective settings join the private service/generation contract and
all existing qualification, prebackup, prestop, candidate, closing and restoration
checks. Unsupported, missing or wrongly typed evidence refuses without value-bearing
diagnostics. All retained files/ancestors and the fresh verification walk are
included in all three descriptor-admission branches; preparation subtracts only
the actual already retained demand.

This is finite invariant-relevant loaded semantic proof, not historical loaded-unit
raw-byte identity. `NeedDaemonReload=false` is only a supplementary pending-change
guard; matching timestamps or disk hashes cannot establish loaded semantics. The
existing trusted-root/systemd assumption and separately admitted operational window
remain prerequisites. The BWS caller reservation does not exclude arbitrary root
writers or manager reloads (including `install_host_probe.py::_install`). Independent
application/runtime loaded-source provenance remains mandatory. Source support does
not qualify any actual private input or grant a later native read, reload, installation
or parent acceptance; those still require the separate whole-operation admission.

At the initial `Unit_DropInPaths` selector, the first failed predicate is reported
only as one finite category: `cardinality`, `allowed_parent`, `basename_length`, or
`basename_grammar`. Classification uses the original already-read property and keeps
cardinality before element shape, then checks parent, basename length, and basename
grammar in the existing order. Cardinality refuses above the fixed maximum of four;
duplicate names/paths retain the coarse selection refusal. Empty selection and valid singleton behavior do not
change. The diagnostic exposes no actual count, path, property value, exception,
digest, or other private input. Prebackup refusal/effect boundaries remain unchanged.
Legacy absent, coarse, value, and `selection` receipts
remain valid. Source26 does not identify the actual failed predicate and establishes
neither a source defect nor native acceptance.

The production `FixedBwsService._config` qualifies each selected control PATH slot
using retained no-follow directory handles and metadata only. An absent slot needs
an unchanged existing ancestor and absent edge. An existing directory admits at
most 128 direct entries: protected same-owner regular files must be non-executable
and singly linked; protected direct subdirectories are not commands and their
contents are not read. Links, special entries, writable/foreign entries, mount
crossings (including same-device bind mounts), changed current lookup roots or
ancestor bindings, and unprovable metadata refuse. No executable search, content
inspection, recursive census or PATH/unit rewriting occurs. Linux mount identities
come from `statx` on held directories; unavailable mount metadata refuses.

The actual candidate manifest binds the control projection to application,
launcher and backup roots and requires zero control writes. Every actual target
parent is included in the retained/current mount projection, so a mount below an
otherwise disjoint root cannot redirect staging, replacement or restoration into
a control slot. These bounded directories contain every admitted target, random
staging/restore file and backup-bundle effect; retained and current namespace
bindings are checked together. Qualification repeats
before backup, before stop, after apply/start, at closing boundaries and after
same-handle compensation. The descriptor envelope includes retained directories,
fresh verification walks and bounded enumeration alongside the installation handle;
prepare charges only remaining demand. Every owned close is attempted once and
uncertainty is sticky across transient and retained cleanup and overrides a
successful/refusal receipt. Compensation restores exact OLD
bytes and rechecks configuration/slots, retaining `compensated_stopped` when legacy
OLD loaded-source provenance cannot authorize restart. Drift retains failure/UNKNOWN
and never permits replay. Existing anchored roots keep their strict anchor checks.
This source support does not qualify the actual private PATH slot, authorize native
installation or establish DEV-heavy, DEV/TEST or parent acceptance.

OLD-kernel refusals retain the coarse `old_kernel_qualification` fallback. Supported
new refusals use `old_kernel_initial_<family>` for service setup, retained-runtime
entry and the first qualification, or `old_kernel_empty_control_<family>` for the
final empty-control configuration revalidation immediately before prepare/backup.
The closed families are:

| Family | Public guard meaning | Supported stages |
| --- | --- | --- |
| `setup` | Fixed DEV/TEST unit selection or qualification call shape | `initial` |
| `retained_runtime` | Registered runtime metadata, retained FD or its ownership/close contract | `initial`, `empty_control` |
| `unit_properties` | Read-only bus transport, typed response shape or required unit/configuration properties | `initial`, `empty_control` |
| `root_control` | Application/control projection, root identity, loader inventory, control hints or final configuration equality | `initial`, `empty_control` |
| `launcher` | Public launcher content/identity, proposed launcher payload or start topology | `initial`, `empty_control` |
| `service_process` | Active/running state, job/control/main PID, unit-process census or root/start/cwd/runtime/argv/main-task identity | `initial` |
| `cleanup_contract` | Required cleanup command tuple and execution contract | `initial`, `empty_control` |

These are explicit finite allowlisted gate values, not private predicate values.
Only the lifecycle's supported refusal type and allowlisted family can refine the
coarse gate at those two transaction sites; unknown, malformed, unsupported or
foreign exception classifications retain `old_kernel_qualification`. No exception
text, argv, transport output, path, environment value, PID/start token, root identity
or credential enters this diagnostic. Existing receipts with no diagnostic or the
coarse gate remain readable and immutable. A classified refusal still has null old,
new and backup hashes and cannot reach prepare, backup, stop or apply. All original
guards, their invocation order and retained-runtime cleanup remain binding.

Root/control now additionally identifies the first failed semantic atom through
`old_kernel_<stage>_root_control__<mode>__<side>__<role>__<guard>` in the same
optional field. The complete finite role/guard vocabulary and per-leaf repair or
UNKNOWN interpretation live in [BWS source-installation refusal diagnostics](../OPERATIONS.md#bws-source-installation-refusal-diagnostics).
It distinguishes every projection field/representation constraint, fixed root
relationship, hint source, directory/anchor/traversal operation and security
predicate, captured-empty identity/loader slot/reopen, zero/multiple anchors,
OLD/proposed comparison, and final phase/mode/saved/repeated-contract check.
Mode is `unknown` until selected; side is `unknown` outside a launcher check.
The two launchers still use the same typed unit settings. No predicate or OS call
is repeated to classify a failure. Missing/non-directory discovery false returns,
successful empty/anchored shapes, descriptor ceilings/lifetimes and all guard,
backup/stop/apply/UNKNOWN/compensation boundaries are unchanged. Discovery-close
uncertainty remains distinct and overrides an earlier predicate while every
owned close is attempted once. Unsupported or malformed claims keep the existing
family/coarse fallback; old absent-field, family and non-prebackup receipts retain
their compatibility rules. A first failure does not disclose later latent defects
or grant repair authority.

Initial retained-PATH refusals additionally use
`old_kernel_initial_root_control__<mode>__<side>__<role>__<guard>` in that existing
optional field. `path_environment` means the PATH branch was reached before
selection; `path_absent` and `path_selected` mean the original complete selector
returned empty or nonempty. Neither reports a count or input identity. Side is
`old` or `proposed` only for `path_hints/launcher_hint`, otherwise `unknown`.
These combinations are **initial-only**; final empty-control and later phases keep
their family/phase outcomes. The original discovery vocabulary is unchanged.

The following is the complete added finite vocabulary. Each guard names the
first original atom, or the original operation whose cause remains UNKNOWN:

| Source role | Exact guard symbols | Minimum decision or explicit residual |
| --- | --- | --- |
| `loaded_slots` (`path_environment`); `parsed_slots` (`path_selected`) | `path_population`, `non_path_hint`, `hint_bound`, `path_absolute`, `path_backslash`, `path_nul`, `path_canonical`, `component_bound`, `misleading_hint`, `slot_absent`, `duplicate_components` | Requalify respectively the sole-PATH population, other control hint, 16-component bound, absolute form, forbidden backslash/NUL, canonical components, 32-component path bound, misleading root substring, control-slot presence or uniqueness. Which empty/dot/parent component failed is UNKNOWN; no second inspection. Branch/typing/regex-excluded rows are defensive, not claimed reachable initial failures. |
| `path_hints` (`path_environment`) | `environment_files`; `launcher_hint` (separate `old`/`proposed`) | Requalify the named unsupported hint source before DropInPaths; no unit edit/removal is authorized. |
| `config_footprint` | `population`, `application`, `launcher_parent`, `construction_unknown` | Requalify the manifest footprint population, application binding or launcher-parent binding respectively. Malformed/unexpected construction is UNKNOWN at this fixed config site. |
| `binding` | `construction_unknown`, `slots_changed`, `selection_changed`; `loaded_assignment` (`path_selected`); `branch_changed` (`path_environment`) | Unknown initial construction; saved slot drift; complete selection drift; disk/loaded sole-PATH disagreement; or departure from the supported branch. Each requires its named binding to be requalified. A fresh initial service starts without a saved binding. |
| `ancestor`, `control_root`, `application_root`, `launcher_root`, `backup_root`, `effect_parent`, `selected_parent`, `slot_descent`, `slot_census`; also `retained_directory`, `current_directory`, `fresh_directory` | `directory_fstat_unknown`, `directory_type`, `directory_mode`, `directory_owner`, `directory_inheritable_unknown`, `directory_inheritable` | At the static caller role, distinguish unavailable fstat, required directory type, writable-mode predicate, accepted owner pair, unavailable inheritance query and inheritable FD. Requalify that invariant; unavailable operations have UNKNOWN OS cause. No metadata value is disclosed. |
| The first nine directory roles above | `directory_absolute`, `directory_component_bound`, `directory_canonical`, `descriptor_bound`, `open_unknown`, `mount_crossing` | Requalify representation/bounds, descriptor capacity, unavailable no-follow open, or same-mount proof respectively. No alternative lookup or retry is implied. Ancestor is the original recursive ancestry, not an inferred private path. |
| `selected_input`, `content_input`, `retained_input`, `current_input`, `fresh_input` (`path_selected`) | `file_fstat_unknown`, `file_type`, `file_link`, `file_owner`, `file_mode`, `file_size_positive`, `file_size_bound`, `file_inheritable_unknown`, `file_inheritable`, `file_access_unknown`, `file_access` | Requalify the selected file's regular type, single link, exact owner, original forbidden mode mask, positive size, per-file ceiling, noninheritance or read-only access as named; query failures retain UNKNOWN cause. The original mode mask is one predicate, not a guessed individual bit. |
| Every directory/file identity role above | `mount_platform`, `mount_libc_unknown`, `mount_buffer_unknown`, `mount_statx_unknown`, `mount_statx`, `mount_unpack_unknown`, `mount_mask`, `mount_identity` | Qualify supported Linux; or diagnose the fixed libc/buffer/call/unpack operation; or requalify statx success, requested mask or nonzero mount identity. Native cause/errno/mount value is UNKNOWN. No fallback metadata source is used. |
| `retained` | `retained_version` | Previously held version changed; which member differs is UNKNOWN. Preserve refusal and requalify the complete retained proof. |
| `footprint` | `tuple_type`, `population`, `member_mapping` | Requalify the manifest producer's exact tuple, population or mapping shape. Real NativePorts constructs the complete three-root tuple; malformed shapes remain direct defensive guards. |
| `roots` | `equal`, `above`, `recorded_identity`; historical `below` remains readable | Distinguish root equality, the earlier root below the current root, or recorded root identity disagreement. Requalify disjointness or bound root proof; the differing identity member/cause is UNKNOWN. |
| `roots_application_control`, `roots_launcher_control`, `roots_launcher_application`, `roots_backup_control`, `roots_backup_application`, `roots_backup_launcher` | `below` only | The current schema root is below the earlier compared schema root, in the original control/application/launcher/backup order. Requalify disjointness; the public pair alone establishes no safe topology remedy. |
| `effect_parents` | `tuple_type`, `empty`, `bound`, `member_type`, `duplicate`, `outside_effect` | Requalify the producer's exact tuple, nonempty coverage, bound, string members, uniqueness or confinement to application/launcher effects. No subset can be adopted. |
| `selected_parent` (`path_selected`) | `equal`, `below`, `above`, `identity_alias` | Distinguish each protected-root relationship from directory identity alias. Requalify footprint disjointness or lookup identity, without exposing a path. |
| `selected_file` (`path_selected`) | `descriptor_bound`, `open_unknown`, `mount_crossing`, `identity_alias`, `aggregate_size` | Distinguish capacity, unavailable file open, mount crossing, file alias and whole-vector declared-size overflow. Directory alias, per-file size and aggregate size have different decisions. |
| `selected_content` (`path_selected`) | `pread_unknown`, `returned_length`, `post_read_version`, `grammar`, `assignment_disagreement` | Requalify unavailable bounded read, length proof, post-read version, supported two-line syntax, or agreement across all selected assignments. A regex refusal has UNKNOWN internal syntax reason; a version comparison has UNKNOWN changed member. No classifier is run afterward. |
| `loader_app`, `loader_scripts` | `stat_unknown`, `present` | Diagnose unavailable no-follow stat, or requalify the named captured-empty loader slot. Missing remains successful absence. Presence establishes neither type/content nor safe removal. |
| `slot_descent` | `stat_unknown`, `not_directory` | Diagnose the unavailable edge or requalify unsupported lookup topology. A missing edge still stops descent successfully. |
| `slot_census` | `before_fstat_unknown`, `scandir_open_unknown`, `scandir_iteration_unknown`, `scandir_exit_unknown`, `entry_stat_unknown`, `entry_bound`, `entry_owner`, `entry_mode`, `entry_type`, `entry_executable`, `entry_link`, `after_fstat_unknown`, `directory_time_drift` | Unknown operations stay separate at their fixed sites. Other guards separately require bounded direct population, exact owner, nonwritable mode, supported directory/regular type, nonexecutable regular file, single link or stable directory times. Which timestamp changed is UNKNOWN. Direct subdirectories are still accepted without recursion/content reads. |
| `absent_edge` | `stat_unknown`, `appeared` | Diagnose unavailable repeat stat, or requalify an edge that appeared. Absence remains success; no entry type/content is inferred. |
| `current_edge`; `fresh_edge` | `stat_unknown`, `held_version`, `edge_identity`; `open_unknown`, `version` | Separately requalify current namespace availability, held proof, device/inode edge binding, fresh-open availability or fresh-view agreement. Different recorded members remain UNKNOWN. Fresh FDs retain their original finally-close. |
| `snapshot`; `walk` | `disagreement`; `unexpected_unknown` | Complete saved snapshot drift, or an otherwise unexpected operation at the fixed revalidation boundary. Preserve refusal/uncertainty and requalify; the changed field or native cause is UNKNOWN. |

The six `roots_<current>_<earlier>` roles are selected only after the original
`current.startswith(earlier + '/')` predicate has failed disjointness. They admit
exactly twelve combinations: `path_absent` or `path_selected`, side `unknown`,
guard `below`, at INITIAL only. There is no additional path read, predicate,
classification or later-pair inspection. `equal`, `above`, `recorded_identity`,
original discovery and final empty-control/later-phase exports are unchanged.
Pairs among the fixed control/launcher/backup roots are defensive under their
mutually disjoint production constants; synthetic coverage of all six is not a
claim that every pair can reach this initial branch through prior gates.
The lower installation manifest still independently requires disjoint roots.
The verified candidate Source RPC runs the candidate producer and finite readers
before installation; a refusal leaves the installed OLD validator/source intact.
Legacy `roots/below` receipts remain readable and reconciliation returns them
unchanged. Source28's historical role pair and safe compatibility remedy remain
UNKNOWN; this source support grants no native read/retry, installation, DEV/TEST
admission, capture or parent closure.

Unless narrowed above, walk roles use `path_absent` or `path_selected`; all sides
are `unknown`. Symbols never include an index, native path/count/content/digest,
mode/owner value, environment, argv, exception/type/errno or stack information.
The same original call supplies the diagnostic: no extra OS read, predicate,
parser, census or walk is introduced. Whole-vector metadata still precedes any
content, with the unchanged 4096 accepted /4097 returned-byte budget including
failures. Full typed Environment order, six loaded-property checks, FD envelopes,
source/target C/D and exact Git launcher binding, generation/compensation and
original-handle rules remain mandatory.

Actual owned closes are attempted once; replacement FDs are never closed and
sticky retained/transient close uncertainty overrides an earlier diagnostic.
Existing unresolved assembled paths retain fatal exit 78, no outer stdout/terminal
response and their owner. Transient PATH-close uncertainty publishes no terminal
receipt. The original retained-runtime-close path can retain one inner
`old_kernel_initial_retained_runtime` fallback with null generation/backup fields;
that record does not override the outer failure or establish a completed operation.
An `__provenance_unavailable` suffix still means scoped
early executed-source comparison was unavailable; no suffix is not final caller,
loaded-source or FULL proof. Unknown/foreign/subclass/missing/malformed metadata
keeps the existing family/coarse fallback and legacy absent-field receipts remain
readable.

This source support does not identify Source27's native failure site, cause or
profile fit. Source27 remains one closed initial refusal with no backup/stop or
installation; it proves no later PATH or loaded check passed. Changed source bytes
need their natural matched image and a separately applicable native decision.
Same-image DEV, TEST and parent acceptance remain separate and open; these symbols
authorize no native observation, repair, replay or subsequent operation.

Initial unit-property failures can refine the same field to
`old_kernel_initial_unit_properties__<site>__<kind>`; the closed method/property
sites and allowed `backend`, `decode`, `signature`, `shape`, and `value` kinds are
defined in [BWS source-installation refusal diagnostics](../OPERATIONS.md#bws-source-installation-refusal-diagnostics).
They annotate the original initial OLD call, including the PATH preconditions,
post-config reads and distinct final cleanup read, without another bus call,
observer, predicate, value export or accepted-input change. Existing launcher,
cleanup, service-process and root-control semantic families remain intact.
Backend/typing is not a native-cause diagnosis; a required-value mismatch names an
existing precondition and authorizes no configuration repair. Unsupported metadata
retains family/coarse fallback; final empty-control and legacy receipts remain
compatible. Compound reads, byte order, cleanup precedence and sticky uncertainty
remain unchanged, and an uncertain close is never retried. Source23's original
`refused_before_backup / old_kernel_initial_unit_properties` remains coarse and
UNKNOWN. Source delivery neither replays it nor establishes native installation,
DEV-heavy, TEST or parent acceptance; changed source needs a newly matched image
and the native owner's separate whole-operation decision.

The captured-empty PATH `Unit_DropInPaths` diagnostic distinguishes the original
selector's `selection` refusal from read `backend`, `decode`, `signature`, `shape`
and `unsupported` classification. `shape` includes the existing list/element
representation checks; `unsupported` identifies a read refusal with no supported
classification. These are closed, value-free kinds in the existing optional field;
the legacy `value` spelling remains readable. No path, count, property value,
exception text or private artifact is disclosed, and Source25's actual cause
remains UNKNOWN.

Before attributing an initial OLD guard to the candidate, the transaction compares
the existing loader's executed-byte hashes and origins with the already computed
verified-candidate manifest. It performs no additional native read and preserves
the original call order. An unavailable binding retains the finite cause with
`__provenance_unavailable`, explicitly withholding verified source attribution.
The later full caller-source verification remains in its original position before
backup; the early comparison changes no refusal decision, success rule, close
contract or effect gate. Legacy absent-field, coarse, family and refined receipts
remain valid without retroactive provenance claims. This source-only support
establishes no native installation, replay or DEV/TEST acceptance result.

Historical Source20 remains `refused_before_backup / old_kernel_qualification`.
Source21 remains `refused_before_backup / old_kernel_initial_root_control`; its
exact predicate, native values and selected mode remain UNKNOWN. New diagnostics
do not retroactively classify either result, allocate Source22, replay a consumed
attempt, or establish native readiness or DEV/TEST acceptance. The retained native
effect owner alone owns a separately decided later operation under #6170. The
clean caller checkout, exact Git launcher and candidate C / OCI image D revision
binding remain mandatory: changed diagnostic bytes need a newly matched C/D,
not reuse of the historical 9ca8/0bb6 pair. Source delivery grants no host,
service, credential, observation or installation authority.

Text activation still authenticates existing secrets and the real PostgreSQL
backend, selected existing root, instance ownership, principal and runtime floors,
restart fences, writer exclusion, migration inventory/execution and rollback
constraints. It runs the ordinary source-bootstrap preflight and settings check
after migrations. It omits embedding/model probing, selected-source replay,
legacy identity reconciliation, vector repair and strict derived-index readiness.
Only API and the managed Companion gateway are recreated; worker, watcher and
capture-watch remain stopped. API startup omits index/cache warming, and capture
omits the optional standing-question classifier/proposal (`registration_state:
unavailable`). Capture append, WriteGuard/context refusal, governed-write receipt
and event persistence retain their existing paths.
Workspace reads omit the optional missing-UUID heal and preserve original bytes;
a missing persisted identity stays visibly unresolved.

The app assembly enforces a finite method/path boundary: GET orientation,
vault-browser, workspace, vault-link-index, vault/notes and vault-related under
`/api/companion`, plus GET active-context/selection and vault/notes/scoped for an
already selected session. GET vault/context retains the existing proof harness's
exact selected-root/vault-ID diagnostic. POST capture and capture/compatibility preserve the
served client's existing document-bound write transport. Read-only briefing/today
and existing health/status/version/metrics diagnostics remain. The session reads
retain their real principal/context guards; compatibility capture retains its
document write precondition and WriteGuard. Other routes and methods, including
ASK/search, Canvas, TTS, first-contact generation, picker mutations and note-save
mutations, return `activation_scope_unavailable` before dependencies or handlers.
Health uses cached model observations and retains its actual readiness failures.

The active API reports scope in response headers and health diagnostics; scoped
health and the deployment receipt explicitly carry `full_channel_qualified:
false`. The native terminal receipt binds `activation_scope`, and cannot satisfy
a full-scope request. Text completion checks liveness, scope and exact version;
it is not full health, heavy/journaling acceptance, a signed TEST promotion PASS,
or PROD qualification. Source/CI delivery is separate from admitted DEV/TEST
capture/find/open proof under #6321 and native effects under #3347. Their fixture,
current-day-briefing-or-disabled-producer and consumed-operation no-replay
preconditions remain mandatory.
The browser proof harness recognizes only the plain and compatibility capture
paths, sharing one armed, durably consumed capture budget across both. Its
response interception and offline abort follow those same exact paths.

Repository-only public-file transaction support (#6331) is available in
`app.ops.bws_control_installation`. Its callable `install_public_files` consumes an exact
finite reviewed manifest, replacement bytes and authenticated application/control/launcher/backup
root identities. It accepts Python files below `app/` in the application and control roots, Python
files below `scripts/` in the application root, the application's separately loaded
`config/secrets/host_secret_contract.json`, and the fixed `yggdrasil-bws-deploy` launcher only.
It validates no-follow ancestor/file identities, ownership, single-link regular files, exact
before hashes/modes or absence, and after hashes. The loaded `scripts/__init__.py` may retain its
tracked mode `0755` in the old generation; the candidate source replacement is normalized to
`0644`, and same-handle compensation restores the exact prior mode. Other source/JSON replacements
are mode `0644`; the launcher is mode `0755`. Already-matching targets retain their inode and
timestamps.

Before replacing a target, the component saves actual before bytes and supported modes (or an
absence marker), fsyncs each backup and publishes a manifest inside an exclusively created
mode-`0700` bundle. The bundle directory is never renamed over another pathname. Its live
descriptor and every created backup inode remain held through publication/readback, so an
exception after fsync cannot authorize adoption of a foreign same-byte bundle or claim success.
Any existing bundle name refuses reuse; incomplete/published bundles and historical pins are
retained. A partial install compensates only exact inodes written by that invocation, restoring
actual before bytes/modes or removing its own newly created target. Foreign/drifted targets and
missing, malformed or substituted backup material refuse compensation without overwrite.
The expanded full-source path validates every backup hash and bundle entry before apply, after apply,
and before compensation. Before each target effect, including compensation, it retains the existing
complete per-target check: all held roots and ancestors, bundle inventory, manifest and every saved
before-file are rechecked by identity, version, and content hash. This preserves refusal when any
different saved file drifts between target effects. The regression uses the public example's
8,102,989 aggregate changed-payload bytes, 229 entries and 169 prior files. Apply plus compensation
perform 461 complete bundle checks, reading 78,370 backup-file contents (2,765,700,811 bytes) in
the synthetic filesystem. This is the measured finite availability cost under the existing source
ceilings; it does not add a runtime work limit. The generic 192-entry path keeps the same complete
per-target check.
Explicit compensation raises a typed refusal with its live handle and per-target outcomes on
any failure; invalid backup material refuses even when every target was already matching.
The invocation-local handle exposes refusal/compensation outcomes and must be closed to release
descriptors; it is not a persisted restart authority. Explicit compensation is one-shot, and
there is no retry/adoption/replay loader, CLI, automatic post-merge hook or live-success receipt.

These are **file mechanics only**, proved with temporary-filesystem tests. The caller must
already hold authenticated exclusion of other writers for the complete handle lifetime;
component directory flocks serialize cooperating component calls only, not native admission.

The fixed full-source caller uses a finite source-manifest budget separate from the generic
public-file and loaded-module limits. The old disk inventory and candidate Git tree each retain the
4096-file and 64 MiB source bounds, with the existing 8 MiB per-file bound. Before backup, the
transaction also checks the prospective combined application/control Python inventory against the
same 4096-file and 64 MiB limits. Its maximum manifest size is derived from the two bounded source
inventories plus the fixed contract and launcher entries: `2 * 4096 + 2 = 8194`. This counts at
most one entry per old or candidate source path, covering create/update/delete accounting, plus the
contract and launcher entries. Before backup the transaction adds new source files to the
measured current 32,768 directory-entry count. It takes no credit for planned removals.
The file mechanic can create missing parents for new files under the #6751 rules. The lower full-source validator repeats the manifest-entry and 64 MiB aggregate-payload
checks before backup; the generic public-file path retains its 192-entry limit, and loaded-module
provenance retains its independent 190-module limit. These budgets do not change file/path,
ownership, root identity, hash, mode, writer, caller, generation, admission, or compensation guards.

Before constructing the service lifecycle or allocating a backup, the fixed source path reads the
current process's open-descriptor count and finite soft and hard `RLIMIT_NOFILE`. Unknown,
unreadable, invalid, or inadequate hard capacity refuses before effects. Required peak headroom is derived from the actual changed roots,
target parent paths, and prior-file count: retained roots/ancestors and target parents, prior and
backup files, bundle and manifest, one applied inode descriptor per change, and up to two additional
descriptors for each restored prior target. It adds nine bounded transient descriptors: one held
runtime file, the seven parent-side descriptors that `subprocess.Popen` can hold while starting the
fixed command with `DEVNULL` stdin and captured stdout/stderr, and one backup-directory enumeration
descriptor. These transients are summed even though the current serial lifecycle does not overlap
the listing and subprocess. The production source manifest also carries the measured descriptor
peak of the complete installed-inventory walk. That peak includes root ancestors, recursive directory
descriptors, the second parent chain opened for each source read, and deep empty directories; file
application does not create or remove directories. Admission includes that walk while the prepared
handle and runtime reader remain held. Admission also includes the maximum retained descriptor set
for one service-configuration control-root projection while that handle and runtime reader remain
held. The projection bounds 16 public path hints at 32 components each and includes two retained
anchor probes at each possible ancestor (`4 + 16 * (32 + 2 * 33) = 1572` descriptors). Repeated
configuration checks are serial and close each projection's descriptors before the next call. The
descriptor census conservatively counts one extra
descriptor for its own enumeration. The validator repeats this check immediately before opening
roots or allocating the bundle, using the same inventory peak and accounting for the already held
runtime descriptor. The 8194-entry manifest ceiling does not promise capacity under arbitrary
process limits.

Only the exact verified launcher's one-shot `__main__` source RPC can establish a
temporary soft descriptor envelope. The current kernel task census and Python thread identity must
prove that this is the sole thread in that same process. Adequate soft capacity is a no-op. Otherwise,
the source process raises only its own soft limit to the finite minimum of its trusted current count
plus the unchanged required peak, within its unchanged existing hard cap; a fresh ordinary guard
must then pass. Caller arguments, environment and RPC input cannot supply a budget or opt in.
Imported/reusable RPC calls, the shared `serve` supervisor and other actions are ineligible. No hard,
parent/other-process, unit, systemwide or persistent resource setting is changed. Related synchronous
Git/service command children terminate inside this invocation; the independently managed unit does
not inherit the source RPC's soft limit.

The source caller retains its original limits and strong references to its file handle and runtime
lifecycle until cleanup. After success, refusal or exception, it restores and reads back the original
limits only after those owned descriptors are proved closed. If closure, the unchanged hard cap or
restoration cannot be proved after a limit-change attempt, the dedicated CLI terminates with status
78 before returning or running unrelated Python/exit hooks. Process death closes remaining owned
descriptors; it does not authorize adopting an unfinished operation. No shared or later work can
inherit a changed envelope. This enabling support neither identifies Source19's unknown inner
predicate nor establishes native capacity, installation or parent acceptance.

The fixed source caller in `app.ops.bws_installation_transaction` composes those file mechanics
with the existing BWS operation reservation, current writer/caller census, authenticated public
roots, and fixed unit lifecycle. Its first-call route is a direct `rpc dev|test|prod` invocation from a
clean candidate checkout whose `HEAD` equals the requested revision. The request binds that checkout
and the live RPC process, including the checkout identity and launcher-script digest. The old
DEV/TEST supervisor may use the legacy launcher and may not support a source-profile RPC or source-byte
loader; the transaction does not query one. It records the old process/kernel token, unit
configuration, public-root identities, complete on-disk Python inventory under `app/` and
`scripts/`, the old JSON contract bytes, and fixed launcher bytes. This is old-state disk evidence;
it does not claim which bytes the old process loaded. The old contract is read as opaque
before-state bytes: its exact digest and mode are recorded and later rechecked, without applying
current candidate grant policy. Those historical bytes do not grant authority to a candidate. The
candidate Git contract is still parsed under current policy, and invalid candidate bytes refuse
before writes.

Intermediate directories traversed to reach the candidate checkout or authenticated roots may use
mode `0750` when the existing owner checks pass and the directory is not group/world-writable. The
selected checkout and source/control roots, plus required in-root anchors, retain their exact
`0700`/`0755` checks. Sticky/shared or writable ancestors, symlinks, foreign owners, and a `0750`
selected root still refuse; no-follow identity and file-mode checks are unchanged.

The full-source transaction permits one specific retirement (#7033). The files present
only in the old application Python inventory must match all 17 Python files removed by #6862.
The installer checks their exact paths and SHA-256 digests from Git parent
`7efe12f4ea4dc79b10e1183cc243b58271141293`, single-link regular file identities, root ownership and
mode `0644`. Partial sets, extra removals, candidate conflicts and any change to these originals
refuse installation. A normal upgrade with no removals follows the existing path. The generic file
installer, control root, other file types and directories receive no removal permission.

The same durable backup bundle stores each original before service stop. A null
`after_sha256` in its manifest denotes an absent target, distinct from an empty file. After the
verified stop, the transaction rechecks the originals and backup, removes the files under the
exclusive reservation, syncs their parent directories and verifies absence and the complete new
inventory. If compensation is required, the live handle restores the saved contents and modes
only into still-absent names. A foreign occupant or damaged backup prevents a successful restore
claim. Retain the bundle and unresolved owner for reconciliation in that case.

Before mutation, the transaction checks the exact candidate Git tree without importing or executing
candidate modules, compares it with the current no-follow disk inventory, validates candidate file
modes and JSON separately, and refuses missing, untracked, duplicate, unexpectedly deleted, symlinked,
unsupported, oversized, ambiguous, or drifting evidence. It prepares one backup handle for all
changed public files. The terminal deployment, container census and retained state must remain
identical at each recheck. The source installer binds the two managed Compose file hashes separately
from the remaining execution inputs, using the same reads. Before backup it verifies the manifest
against the original hashes and candidate payloads for `docker-compose.yaml` and the selected
channel's `docker-compose.<channel>.yml`. Pre-stop checks and recovery still require the original
snapshot. Only the successful installation's final check expects the exact planned hashes for
changed files. When a planned Compose file changes, the installer renders the planned contents with
`docker compose config` before backup. It uses the installed project directory, environment files and
overlays, and requires the rest of the snapshot to equal the original. From this it predicts the
complete final census and execution context. The final check requires exactly that prediction, so any
other rendered field, overlay, mount or protected input must still match. A planned change to the API
container's resolved environment is refused before backup at `planned_writer_snapshot`, because the
running container cannot match it. Unexpected drift stops the new
generation and retains ownership evidence. Ordinary source operations retain the complete
execution fingerprint. The terminal deployment's revision and image may differ from the separately
verified requested candidate. An ordinary existing-secrets terminal plan may omit authority cutover.
That path reloads and matches the existing native owner configuration,
requires the explicit pin/runtime `VAULT_HOST_ROOT` to agree with the installed DEV/TEST channel,
root selectors and mounts, and uses the same complete writer and retained-state census. It does
not synthesize a binding or cutover selection. A plan carrying authority cutover still validates
its selected inputs. Missing or mismatched terminal requests, unproven owner/context, unknown or
transitioning writers, and changed configuration or census refuse before backup or service stop;
later drift retains the existing exact-generation stop and unresolved-owner behavior. These
repository checks do not qualify live installation or parent acceptance.

The source installer also counts the separately rendered ADR-0070 services
(`remote-ingress`, `remote-mcp`, `remote-consent`) in the channel's Compose project.
It leaves running and stopped containers in place and compares their identity, image,
configuration, mounts and runtime state at every recheck. A changed or missing container
fails the comparison. The installer still rejects duplicate services, the one-off
`remote-admin` and any other service outside the app's Compose files.

While holding the exclusive BWS reservation, it
installs the candidate fixed launcher first through that handle. The new launcher's pre-import
`ExecStopPost` path sees the
exclusive lock and exits through its no-write cleanup path. The transaction then rechecks callers
and the protected writer census, stops and verifies the exact old process, and only then installs
the remaining candidate source and JSON files through the same handle.

Only the newly started candidate supervisor must provide the complete source-only profile. The
fixed launcher disables bytecode writes and loads `app.*` and `scripts.*` modules from stable,
no-follow source reads; the candidate profile checks the complete installed inventory and JSON
contract against the expected candidate, then checks each reported loaded module hash and mode
against that inventory. A one-use start grant binds service startup to the exact operation and
generation. The transaction keeps the owner and backup handle through
candidate verification, compensation or install, handle/runtime closure, final profile and writer
rechecks, and the redacted terminal receipt. It never repeats a service start or adopts an
unresolved owner.

If candidate installation fails after the old service is verified stopped, compensation restores
only exact writes from the original handle. When the file mechanism has already completed
that compensation after a failed PROD replacement, the transaction rechecks the verified
stop against the restored launcher before recording the outcome. The prior service is
restarted only if its restored runtime can also be qualified. The legacy supervisor in this first-call path has no loaded-source
profile, so after a post-stop failure the transaction leaves the service stopped and retains
ownership evidence; it does not claim a verified old-runtime restart. Unknown cleanup or drift also
leaves it stopped and keeps the owner unresolved. A failure before requesting the old service stop
can compensate the staged launcher through the same handle. If the stop was requested but its
outcome cannot be verified, the transaction preserves the owner and backup evidence without
retrying the stop, compensating the launcher, publishing a terminal receipt, or continuing with
source/JSON installation. An unfinished owner marker survives process loss and is never adopted or
replayed. This repository support covers a single `source-installation` RPC under the channel's
admission rules.

These checks establish repository support only. They do not establish that the actual native
owner, complete caller census, whole `ExecStopPost` no-write path, old/new generations, final
same-handle closure, or one-use effect decision have been admitted for a live operation. The
owner's separate #3347/#6321 gates still control any native call and same-image DEV/TEST
acceptance. Synthetic transaction tests and repository delivery are not an assembled live
installation packet or permission to operate it; #3347 remains open.

If the source-installation RPC caller loses its response, the owner may issue one
`source-installation-reconcile` request for the same operation. The request must
bind the exact operation ID, candidate SHA, image digest and bundle name from the retained owner
marker. Recovery acquires both persistent source-installation locks exclusively, validates the
authenticated owner marker and operation receipt, and proves the transaction-side source lock is
closed before returning the existing receipt. A terminal receipt may retire that exact detached
transaction lock; `unknown` and `compensated_stopped` receipts are returned as unresolved and
retain the owner evidence. Missing, mismatched, malformed, live or ambiguous state returns a
finite unresolved result and retains every hold. The request never starts, retries, replaces,
adopts or releases an installation based on a different owner marker, and it is not a generic
observer or a permission to operate a native host.

New caught `refused_before_backup` receipts carry a value-free `prebackup_gate` from this finite base
set: `channel_lock_entry`, `channel_owner_check`, `caller_census`, `current_writer_snapshot`,
`authority_cutover`, `candidate_verification`, `old_disk_state`, `owner_launcher_profile`,
`backup_roots`, `source_manifest`, `descriptor_capacity`, `descriptor_capacity_unknown`,
`descriptor_capacity_insufficient`, `descriptor_capacity_ineligible`,
`descriptor_capacity_admission_refused`, `candidate_profile`, `old_kernel_qualification`,
`qualified_writer_snapshot`, or `generation_qualification`, plus the explicit OLD-kernel stage/family
combinations defined in Native source preflight and recovery above. The field classifies the producer gate
that refused without storing exception text or request values. The descriptor-specific gates
distinguish unknown accounting/peak metadata, qualified inadequate capacity, an ineligible process,
and failed resource admission. The earlier `descriptor_capacity` label remains valid and does not
identify an inner predicate. No numeric descriptor or limit values enter the receipt. `authority_cutover` classifies
validation of a present cutover selection after `bound_plan`; ordinary-terminal owner/context
refusals remain `current_writer_snapshot` (or the qualified recheck gate). Its presence does not
establish the cause of the earlier observed refusal. The canonical validator continues accepting legacy refusal receipts
without this optional field and rejects unknown labels or use on other statuses. Status and null
generation/backup meanings are unchanged.

For full-scope BWS deploys, the target image's native-source embedding dependency is preflighted before the
migration writer drain. A strict Product embedding route selects the current provider/model; the
redacted Compose handoff exposes only those two fields. If Ollama is selected, the deploy starts the
existing channel Ollama service, verifies or pulls that exact model, and probes the Product
embedding client once with the fixed text `Yggdrasil deployment preflight`. The probe does not read
or send vault notes and does not select a fallback. If readiness fails, the deploy exits at
`source_projection` before draining writers or stopping/recreating app services, and attempts to
restore the prior channel pins and remove only a migration marker created by that attempt. If that
compensation fails, the deploy exits closed while preserving recovery snapshots and the pending
marker. The Ollama service may remain running and its model cache may remain populated. This
preflight leaves the source-backed
repair operation below unchanged; that operation still runs after migrations.

The probe's fixed child exit statuses 114–118 map respectively to
`embedding_probe_client_failed`, `embedding_probe_identity_mismatch`,
`embedding_probe_generation_failed`, `embedding_probe_vector_invalid`, and
`embedding_probe_cleanup_failed`; unknown exits (including 119) retain `embedding_probe_failed`.
Status 121 maps to `embedding_probe_executor_busy`: the routed client exhausted its bounded re-send
of the Model Access executor's pre-dispatch `executor_busy` refusal. A candidate image without that
typed error keeps reporting the busy refusal as 116.
Status 120 maps to `embedding_guard_refused` and is reserved by the supervised Compose wrapper when the
inherited BWS guard refuses before Docker executes; the receipt retains no checkpoint, status,
or other private guard payload.
This probe-only status namespace is separate from source-worker checkpoints: worker exits
114–119 or other unsupported statuses retain generic worker failure, never probe attribution.
Only these allowlisted reasons cross the supervised wrapper into the native operation journal,
same-operation reconciliation and post-merge controller checkpoint. Cleanup is attempted for an
acquired client, with the original failure taking precedence. Child output, exceptions, responses,
endpoints, paths, credentials, source identity and probe content remain private.
There is no provider substitution or identity fallback, no replay of terminal operations, and no
authorization to start TEST/journaling acceptance or mutate Product/vector/vault data.
The remote Product client requests checked network-router cleanup only for this probe; normal
best-effort close behavior and existing vector acceptance/conversion rules remain unchanged.

Repository support for native BWS source recovery (#5918) adds one fixed API-consumer one-shot
after instance-state finalization and migrations, before ordinary API/worker/watcher/capture/UI
recreation. The candidate image must contain `scripts/start_api.sh`'s source-only mode and
`app/ops/native_source_bootstrap.py`; upgrading only the host tooling cannot add that image code.
The run-only `channel:expected-SHA` selector grants no authority: the existing inherited worker
guard, API instance/ownership preflight, selected vault, migration authority and file-backed
PostgreSQL consumer remain required. The one-shot keeps the normal API command/bootstrap and
uses `--no-deps`, so an unready old API or UI health dependency cannot prevent reconstruction.

Within the selected API command, preflight validates the configured backend through the canonical
`app.objects` backend facade before the API migration command and requires PostgreSQL without
constructing a StorePort. StorePort resolution is deferred until a vault root is selected and
Product readiness must be checked. An absent root keeps the API on its idle path without StorePort
construction or a SourceAction.

With the ordinary write-capable services stopped, the producer freshly checks Product readiness.
An explicitly unbound API retains its no-vault picker posture without a SourceAction. For a
configured missing, inaccessible or invalid root, the canonical resolver refuses before any
SourceWrite; it cannot select a foreign root or turn the configured error into an unbound API.
For a selected vault, an already usable Product projection with no missing vector rows skips source
replay. A Product-ready projection with missing vectors also runs the existing
`vault-alpha-ingest --max-notes 0 --force --source-backed-rebuild --json` SourceAction; the numeric
`unembedded_object_count` and `non_vector_issue_count` from the read-only index doctor distinguish
this case: replay is eligible only when missing vectors are the sole index issue. An unrecognized
diagnosis fails closed. Otherwise that SourceAction reconstructs the complete selected inventory.
All six counters must be present nonnegative integers, `scanned == ingested`, and
errors/malformed/locked/invalid counts must be zero. A fresh Product readiness check and the
existing strict index doctor must then pass with zero missing vectors. Other index problems remain
blocking and do not trigger an unrelated source replay. Missing summaries, partial work, refused
context or an unready index fail the operation; child streams stay private.
After retained-source replay, a fresh non-strict doctor may identify a remaining vector-only gap
outside that inventory. The same supervised, stopped-writer SourceAction then invokes
`index repair-missing --json` across canonical ObjectStore rows in the selected binding. Only
provenance-complete admitted vault notes with canonical text are eligible: vault origin, a retained
replay recipe/generation matching stored meaning, non-draft review state, and supported existing
trust metadata are preserved, not upgraded. Candidate-only, untrusted, malformed and incomplete
rows remain absent and refuse the operation. The repair uses the configured embedding identity,
locks and rechecks the source snapshot, and inserts vector plus provenance atomically with
`ON CONFLICT DO NOTHING`. It never resets, overwrites or deletes an existing vector or Product
object. Embedding/write failures retain only the existing finite redacted failure classes; the
strict final doctor still proves whole-binding coverage before any service activation. Repository
delivery does not substitute for parent-owned live DEV/TEST acceptance.
Admission also requires the complete source frontmatter captured by canonical producers; negative
markers at every persisted level remain binding. Legacy rows lacking that snapshot fail closed,
even when body replay provenance is complete. Missing-only repair cannot invent omitted authority
or read raw sources to fill it. Before that repair, stopped-writer native recovery invokes the
separate `index reconcile-legacy --json` stage. It resolves only the stored locator beneath the
active vault through the hardened source adapter, re-proves current profile/source admission and
unambiguous canonical identity, and checks every applicable canonical producer inventory. An alpha-selected source
prepares its evidence-complete vault-alpha projection without source, companion or outbox writes;
embedding generation precedes atomic compare-and-swap Product replacement plus absent-only vector
insertion. A currently excluded source may instead retire only its exact stale rebuildable mirror,
with derived vector state absent; source files, canonical objects, receipts and accepted history
remain untouched. Producer applicability uses the same strict configuration and inventory reader as
the default native registry and optional legacy entrypoints, not an assumption that the registry is
alpha-gated. Native registry activation, selected root, configured event specs and effective scope
come from its ordinary loader's read-only mode: persisted vault identities are required and the
normal settings identity-heal seam is denied. That read-only loader also requires the canonical
settings-rebind bootstrap owner to have provisioned the existing mode-`0600`, single-link ingress
lock. It opens that inode read-only and takes only the shared fence; missing, linked, malformed or
foreign-owned lock authority refuses without creation, repair, transaction recovery or registry
mutation. Recovery drains its actual incremental scanner using memory-only
state and prepares claimed sources through the ordinary registry worker/indexer payload factories.
No source heal, companion, event or ordinary store-write path is invoked. The supported native
Compose graph shares the governed runtime-env and selected-root binding across API/worker/watcher;
no environment synthesis is used as applicability evidence. Missing, unknown, contradictory or
drifting enabled-producer configuration refuses the legacy transition. Registry claims use the
native recipe; otherwise applicable alpha or optional filesystem recipes remain available.
For the optional `scripts/fs_watcher.py` entrypoint, `FS_WATCHER_ENABLE` unset/false means disabled;
true requires an explicit absolute existing `VAULT_DIR`, matching the active root when overlapping.
No default path or presence of `VAULT_DIR` enables that writer. Enabled filesystem sources prepare
only when their existing UUID form is preserved by the actual filesystem adapter; id-only or
encoded UUIDs refuse without healing. Uniqueness covers the union of enabled producer inventories,
including nested-vault files in the legacy filesystem inventory. Applicable filesystem sources
use vault-sync's canonical payload path; excluded sources are not laundered through alpha.
An enabled filesystem root different from the active root (nested, parent or disjoint) refuses
recovery rather than implying Product isolation: vault-sync still owns the compatibility binding.
Native registry claims also prove identity preservation against the ordinary worker's inbox-heal
selector; an id-only inbox source refuses without healing or borrowing another producer's recipe.
For sources excluded from every producer, exact retirement also accepts an already persisted
valid companion UUID matching both the legacy row and canonical Product mapping. Hardened source
and companion snapshots, unique source claims (excluding only metadata sidecars outside every
producer inventory), including actual producer-emitted deterministic/fallback identities as
duplicate-denial claims only, unambiguous companion
evidence and all existing profile/history/relation/CAS fences remain mandatory.
The persisted companion observation must bind the exact current source in the active root;
hash/title discovery alone cannot authorize a moved/reused or foreign source observation.
Replacement still requires explicit producer-preserved frontmatter identity. Invalid declarations and unpersisted
path/fingerprint-only fallbacks never authorize retirement or replacement. No source healing,
identity synthesis/normalization, metadata write or acceptance authority is introduced.
Identity refusals retain five finite remediation classes: `legacy_identity_persistence_refused`,
`legacy_identity_mismatch_refused`, `legacy_identity_ambiguous_refused`,
`legacy_identity_producer_refused` and `legacy_identity_canonical_refused` (worker exits 109–113).
They distinguish absent/invalid persistence, stored/source mismatch, duplicate/ambiguous claims,
producer preservation/heal mismatch and canonical Product disagreement respectively. The private
CLI, bootstrap, deploy diagnostic and operation journal preserve only those fixed classes through
cleanup and same-operation terminal reconciliation; unexpected/private failures remain generic
and fail closed. The legacy generic identity class remains accepted for older worker evidence.

An invalid scalar representation of an otherwise already-established identity is not repaired by
the ordinary producer. The separately reviewed DEV-only operator restoration surface uses a
distinct host/channel owner, exact immutable helper authority, the existing writer fencing and a
fixed content-free request/attempt/terminal lineage. It permits at most one expected-version CAS
that changes only the UUID scalar representation. The attempt marker is durable before dispatch;
after staging, dispatch, failure or uncertainty, the operation is cleanup-only even when the worker
reports `not_written`. It never starts a producer or deployment and is unavailable to TEST and PROD.
When its native terminal remains `unknown` with an indeterminate write phase after exact cleanup has
completed, the native classification remains unchanged. A separate same-ID host reconciliation may
append the distinct `reconciled-unknown` host projection only after re-reading the unchanged native
request/attempt/worker/terminal lineage, proving the exact worker and channel lock absent, proving the
request-recorded writers and fingerprints restored, and refusing every foreign or incomplete state.
This projection is neither committed nor failed and cannot replay the command, worker or CAS. Before
an ordinary source-persistence caller allocates a new UUID, it must use the value-free host admission
preflight and stop when any host operation remains pending; the authoritative operation lock still
rechecks admission after UUID allocation.

`legacy_identity_persistence_refused` is cleared only through the explicit supervised ordinary-
producer operation, never inside source-backed recovery. The host command uses
`postgres_deploy_host <dev|test> <reviewed-helper-sha> --automatic --existing-secrets-only
--persist-source-identity --operation-id <uuid> --image-digest <sha256:digest>` together with the
already-qualified selected vault binding/root/ownership arguments. The digest must be the exact
successful build for that separately reviewed helper revision. Host admission, the native supervisor and the channel
lock bind that UUID to the selected source authority, the unchanged installed writer/provider/model
configuration, and the reviewed helper in that exact immutable candidate image; the candidate is
used only for the bounded one-shot and is not deployed or admitted. The operation stops only the
actually running channel write-capable application services, mounts the selected root through the
canonical full-host overlay when its container root equals the selected host root, or retains the
reviewed `/app/vault` compatibility overlay when the installed binding uses that legacy container
path; TEST appends its channel activation overlay in either case. It then runs the ordinary
`vault-alpha` producer as the configured non-root UID and configured primary GID, without
`--source-backed-rebuild`. That exact primary group is the intended-reader half of the existing
`root:<configured gid>` mode `0440` PostgreSQL password-file contract; the source worker does not
gain root, supplementary groups, or permission-changing fallbacks. The operation performs a fresh
complete selected-inventory persisted-identity
readback with stable source/root snapshots, starts the same existing stopped containers without
recreation, and terminalizes only after its exact owner fence is retired. A crash after producer
completion resumes cleanup from the fixed private producer receipt without rerunning the producer.
PROD, candidate admission,
provider/model replacement and automatic deploy chaining are refused. Child output and source
evidence stay private; the durable `native-source-identity-persistence.v1` receipt contains only
operation/channel/revision, terminal state, bounded counts, eligibility, and one allowlisted fixed
reason. A committed receipt does not prove legacy-row convergence or authorize replay: canonical
mapping and atomic legacy reconciliation remain separate mandatory gates, and the no-progress
classifier must be reapplied before a fresh current-main candidate is admitted.

An explicit `--source-producer-kind registry` selects the separately versioned registry-producer
receipt. It freezes the enabled canonical registry configuration and complete fresh real-scanner
inventory under the current vault binding/GOV shared-effect lease. Every admitted source runs the
same UUID/companion metadata phase used by the ordinary registry handler; the ordinary handler then
continues through its unchanged Product projection, while this supervised mode stops before durable
outbox enqueue, Product projection, vector/indexing, or model work. The phase retains the existing
WriteGuard, provenance, expected-version/CAS, never-overwrite and companion-write boundaries. A
second fresh policy/inventory and persisted UUID+companion readback is mandatory: phase return or a
derived UUID alone is not eligibility. Registry receipts use
`native-source-identity-persistence.v2`, add only the fixed `producer_kind=registry` discriminator,
and otherwise retain the same content-free counters/reasons, exact same-ID cleanup-only replay, and
mandatory delivery-classifier reapplication. Omitting the flag preserves the existing
`vault-alpha` request and v1 receipt byte shape.

Issue #6316 adds a separate, explicit current-state source-operation route for DEV/TEST when
protected MVR authority is intact but an installed watcher is exited and no prior deployment
channel owner remains. This is repository support, not evidence of live #3347/#6300 completion.
It does not reconstruct a departed operation, adopt historical cleanup, initialize ownership,
or start the watcher. The default persistence entry still requires all core writers running.

The read-only invocation is `postgres_deploy_host <dev|test> <reviewed-helper-sha> --automatic
--existing-secrets-only --current-state-source --diagnose-source-identity --operation-id <uuid>
--image-digest <sha256:digest>`, with the existing selected binding/root/ownership arguments.
The host-operation lock, supervisor mutex and channel lock enclose the canonical retained-authority
reader and complete effective Compose census. Registry/ledger/key/lock corruption, pending
authority work, unknown/duplicate services, created/paused/restarting containers, active or
start-capable one-shots, and exact image/configuration/mount/user/population drift refuse. Installed
roles, actually running writers, and retained stopped identities are recorded separately and
revalidated at the worker boundary. The result is the existing aggregate diagnostic, not a
transferable admission boolean.
The predecessor's canonical bound-request reader preserves its stored bootstrap flag: a completed
first initialization may supply terminal lineage, but source admission never performs bootstrap.

Source prepare/finalize actors remain read-only and network-none without database credentials.
The separate volume-free witness reads only the verified existing channel password source through
the explicitly declared `postgres-source-witness` consumer. A bounded channel/revision/digest-bound
private stdin envelope delivers it only to that actor. Its existing `/tmp` tmpfs holds a mode-0600
file used by the canonical no-follow resolver; read-only PGOPTIONS and positive
`SHOW default_transaction_read_only` are both required. Every exit unlinks the file; token-owned
container removal retires remaining tmpfs after interruption. Missing source, conflicting credential
carriers, malformed/oversized frames, unlink/transport ambiguity or incomplete cleanup cannot
produce success or replay. No password is placed in environment values, command arguments,
rendered Compose, receipts or persistent plaintext storage; there are no additional mounts.
This closes a source-verified credential-delivery gap, not a claim that an earlier live diagnostic
had authenticated successfully.
The witness overrides both DSN aliases with the admitted application's credential-free target,
clears inherited password carriers, and verifies its effective target against the private envelope
before connecting. A channel pin cannot silently leave the witness on a stale runtime-file target.

After concrete source remediation, a separately authorized invocation selects
`--current-state-source --persist-source-identity --source-producer-kind registry` with a fresh UUID
and the same normal authority/candidate inputs. It rechecks the complete fixed source selection and
policy under the existing current-binding effect fence before any ordinary metadata producer call.
Invalid, ambiguous, conflicting, protected or drifting input refuses; missing UUID/companion data
uses only the existing strict ordinary creation contract. It stops/restores the proved prior running
set only (empty sets issue no stop/start), preserves every retained stopped identity and provider/model,
and requires full eligible persisted readback. The actual channel lock accepts exactly the legacy
source marker or its registry variant with `producer_kind=registry`; unknown fields/discriminators
remain refused. Attempted or uncertain same-ID continuation is cleanup-only, never producer replay.
For a retained own one-shot, cleanup authenticates the immutable request, exact channel fence,
candidate image and operation/token before removal, then repeats the complete authority/census
postproof before restoring writers. Foreign resources cannot borrow this cleanup ordering.
Complete source admission reuses the strict producer's pure input guards before the first selected
source can be changed: UUID spelling, protected source, companion storage and existing companion
type/parse/identity/overwrite rules. Missing companions are distinct from malformed existing files;
the producer repeats its evidence guard immediately before writing.

The continuation is diagnostic and #6300 remediation, then freshly admitted ordinary registry
persistence, exact cleanup plus eligible readback, delivery-classifier reapplication, and a
**separately authorized ordinary deployment**. Neither source result allocates or starts a deploy.
Only that deployment's existing instance preparation, migration, source projection and service
recreation chain activates the qualified watcher. Live host convergence and same-candidate DEV/TEST
acceptance remain parent-owned, with separate effect clearance; consumed historical operations and
the full RSC-06/MVR-06 recovery boundaries are unchanged.

Supervision failures retain only a closed content-free stage reason. A worker context/preflight
refusal returns a validated failed receipt rather than disappearing behind a transport exit, while
unexpected worker failure remains a fixed generic worker reason. The native supervisor separately
classifies exact-owner lock acquisition, locked runtime guard, writer stop, worker transport,
owned-worker quiescence, worker receipt validation, producer-receipt publication, writer restore,
and exact-owner lock retirement failures. It never retains child output, exception text, source
identity or paths, environment or mount values, or credentials. A valid worker/producer receipt is
preserved unchanged in its producer entry; if restore or retirement later fails, the final terminal
instead records that cleanup failure and retains the exact same-ID cleanup authority. These reasons
are diagnostic evidence only. They do not create source eligibility, admit a candidate, authorize
deployment, or permit an operation replay.

The installed Docker environment snapshot distinguishes a bare `NAME` from `NAME=`: a syntactically
valid bare optional name is an unset and is omitted from the helper environment, while an explicit
empty or assigned value is preserved exactly. No unset may inherit an ambient host value, a Compose
default, or a candidate-image value. Duplicate names across bare/assigned forms, malformed,
non-string or NUL-bearing entries, bare required channel/topology/provider/store selectors, and any
`BWS_ACCESS_TOKEN` key presence refuse before the request or ordinary producer can run. This is
repository support only; it is not DEV/TEST deployment or acceptance evidence.
When semantic unsets are present, the source-persistence preflight also refuses one when a
value-free structured Compose presence query over the explicit channel `--env-file` reports that
name, or the exact authenticated candidate image bakes it into `Config.Env`; those two Docker
Compose lookup sources are checked before writers stop or the producer starts. The presence query
uses Compose interpolation and fixed sentinels so it covers every accepted project-environment
grammar, including multiline values, without a parallel dotenv parser; project-environment values
are never retained or emitted.
Assigned-only snapshots and retained cleanup do not acquire this unset-specific lookup dependency.

Canonical source-identity helper acquisition retains a finite `image_pull_failure` on
`PostgresDeployError` only when its Compose `pull api` child completes nonzero. The outward refusal
text stays generic. Complete supported public daemon/registry errors map to `registry_unauthorized`,
`registry_denied`, `registry_manifest_unknown` or `registry_rate_limited`; these are observed error
classes, not proved authentication, configuration or host causes. The vocabulary follows the
[OCI Distribution error contract](https://specs.opencontainers.org/distribution-spec/?v=v1.1.0).
Classification accepts only the exact fixed message and optional matching API pull-progress lines,
empty stdout, and at most 16 KiB of combined captured text. Extra/private lines, conflicting or
duplicate errors, unknown messages, malformed text and oversized evidence yield `unclassified`.
No child data, command arguments, endpoint, path, value, identifier, numeric exit status or exception
text is retained in the diagnostic field or emitted. Other commands and source-projection diagnostics
keep their existing contracts. Timeout and pre-pull/qualification refusals remain generic.
Failed pulls stop before image qualification or writer work; success still requires the exact
revision/digest and installed-unset checks. These labels do not change cleanup precedence, diagnose
the previous live failure, authorize a retry/new effect, or establish DEV/TEST acceptance. Live host
diagnosis and subsequent acquisition remain separately governed by the parent operation contract.

The installed-writer fingerprint treats Docker's `Mounts` collection as an unordered set of
complete supported bind/volume records. Partial records and unsupported mount types refuse. Future
requests sort the full serialized records before hashing; no mount field
is dropped or normalized, and environment ordering plus every non-mount container field remains
exact. An earlier order-sensitive request may still use the original exact guard when its digest
equals the current raw Docker order; this preserves ordinary terminal producer cleanup without
weakening any field. If that exact raw guard does not match, a retained request may enter only the
existing failed/ineligible same-operation cleanup path when its exact digest is found in a pre-bounded cross-product
of cyclic rotations of the current complete mount lists. Duplicate records, a rotation-product over
the finite cap, a non-cyclic legacy order, no exact digest match, or any changed mount/non-mount
field refuses. This compatibility proof never rewrites the request or terminal receipt, reruns the
producer, establishes eligibility, or crosses the never-admitted absence boundary. Post-merge host
convergence must bind the installed Linux helper and every imported support module to the exact
reviewed source hashes before that proof is used; installing one helper file is not dependency
convergence. Repository tests and CI are not live cleanup or DEV/TEST acceptance evidence.

If the host has durably marked a source-persistence operation `sent` but the selected native
channel refuses before creating any request, producer receipt, terminal receipt, owned one-shot,
or channel owner fence, the same ID may be retired only through
`--prove-source-persistence-never-admitted`. The existing-secrets-only DEV/TEST command obtains a
fixed-field proof from that exact channel and records `failed/native-absence-proof` under the host lock;
any partial, terminal, locked, owned-container, malformed, foreign, or ambiguous native state
refuses. This recovery never runs the producer, retargets the operation, deploys a candidate, or
continues automatically. A corrected channel requires a fresh operation UUID and all ordinary
source-persistence admission checks.
For current-state diagnostic or registry operations, retain the exact current-state/kind flags and
normal candidate/selection arguments and add `--prove-source-operation-never-admitted` (an alias of
the existing proof flag). Its closed RPC proof binds that kind, mode and exact candidate/selection
request, checks both source-operation artifact namespaces, and refuses actual attempts, retained
workers or a channel fence under the existing host lock and supervisor mutex. Before returning, it
requires the request fingerprint recorded by the host before its first dispatch, then
durably writes and reads back a typed absence-retirement record in that kind's existing attempt file.
This consumes the ID even for a delayed original RPC after supervisor restart; it is neither an
actual diagnostic/producer attempt nor a success receipt. Only the byte-equivalent typed retirement
may be reconciled again. Ambiguous writes/transport remain pending; request drift refuses.
It retires only an already-sent host operation as failed; it cannot adopt another request or turn
an admission refusal into source authority.
A fresh-ID invocation must independently satisfy every ordinary current-state gate.

Malformed, missing enabled-root, contradictory or drifting configuration refuses without mutation.
History dependencies, candidate/staging or untrusted material, changed sources,
redirected paths, duplicate identities and ambiguous policy refuse. Source/policy checks run again
alongside forward/reverse canonical identity and binding-wide canonical source-locator checks,
inside the transaction, including after writes, so partial writes roll back; existing vectors
never get overwritten. Only finite counts/refusal classes cross the private CLI boundary. Missing-only
repair, fresh Product readiness and the strict whole-binding final doctor still follow, before service activation. This is
repository support, not a claim that legacy live DEV/TEST gaps or parent acceptance have converged.
Source-backed replay counts a vector-producer exception as an error, not an ingested note,
and returns a nonzero result with numeric counters. The private native consumer validates
that bounded result and retains only the fixed `embedding_generation_failed` (exit 80),
`vector_index_write_failed` (exit 81), or legacy/mixed `vector_projection_failed` (exit 79)
reason. Generation uses the configured document-embedding route; recovery resolves the durable
index without the ordinary no-op compatibility fallback. Its binding must match the object
producer, and the upsert still enforces provider/model/dimension/normalization identity and stamps
provenance in the same vector write. The deploy producer reports `source_projection` with that
reason after exact-operation cleanup; the real supervised wrapper validates the single exact
allowlisted marker and sends only that finite class to the native journal. Missing, malformed,
duplicate, unknown or injected markers retain `command_failed` (ambiguous stages remain `unknown`).
No exception text, source path, note content or child stream is forwarded. Ordinary ingest
retains its existing best-effort vector behavior. A retry uses the same configured embedding
identity and full selected inventory; the final strict doctor must independently prove zero
missing vectors before candidate activation. This repository repair does not establish live
DEV or TEST acceptance.
Native source diagnostics also classify embedding context, identity availability/validation,
service availability/readiness, configured-model availability/readiness and the fixed probe as
`embedding_context_invalid`, `embedding_identity_unavailable`, `embedding_identity_invalid`,
`embedding_service_unavailable`, `embedding_service_not_ready`, `embedding_model_unavailable`,
`embedding_model_not_ready` and `embedding_probe_failed`. The private bootstrap maps fixed
exit codes 82–89 to `source_preflight_failed`, `source_readiness_failed`, `source_command_failed`,
`source_summary_invalid`, `source_post_rebuild_failed`, `source_doctor_failed`,
`source_settings_failed` and `source_worker_failed`. Writer-stop and exact-operation cleanup
failures are `source_writer_stop_failed` and `source_quiescence_failed`. Supervised timeouts
and TERM/INT are distinct `source_worker_timeout` and `source_worker_terminated`; an exact owned
container's validated Docker `OOMKilled=true` is `source_worker_oom`. Other unknown nonzero
exits remain `source_worker_failed`; exit 137 alone does not establish OOM.
Observer result codes 96–98 are not worker evidence: a raw worker exit in that range remains
unknown. A validated stopped worker checkpoint takes precedence over a generic Compose transport
failure; only supervised timeout/INT/TERM retain transport precedence. Unexpected observer-process
exits never prove quiescence or admit runtime-writer restart.
The source one-shot is not auto-removed. Under the inherited current-operation lock/guard,
the wrapper validates its exact name, Compose labels, operation and revision, proves stoppage,
reads only bounded exit status and OOM boolean, and durably fsyncs the fixed `source_failure`
on the existing operation journal before removal. An evidence-write or cleanup failure preserves
the container/admission rather than declaring successful cleanup. The field survives failed-state
reconciliation and same-ID reads without worker replay; old receipts without it remain valid.
The DEV-to-TEST controller accepts only an allowlisted failed-receipt class and preserves it in
fresh and resumed failure outcomes/checkpoints; malformed or success-attached metadata refuses.
Missing container state never turns a zero status into success. Foreign, drifted or ambiguous
resources remain untouched. No Docker error text, logs or untrusted metadata is retained.
The supervisor accepts these reasons only with one exact `source_projection` stage and one
exact allowlisted reason marker. Other stages or malformed, duplicate, injected or unknown
markers retain `command_failed`. These content-free reasons identify checkpoints, not root
causes or repair authority: they never authorize source replay, semantic fallback, data/vector
mutation or candidate activation. Raw stdout/stderr suppression, candidate/operation binding,
compensation and no-replay semantics are unchanged.
Repository tests establish attribution only. Parent #3347 owns the fresh exact-main DEV-to-TEST
retry and TEST journaling acceptance after reviewed host convergence; these classifications neither
identify the previous live root cause nor establish that acceptance.
Legacy reconciliation additionally preserves the finite classes `legacy_producer_policy_refused`
(exit 90), `legacy_source_refused` (91), `legacy_admission_refused` (92),
`legacy_identity_refused` (93), `legacy_race_refused` (94), and `legacy_write_failed` (95).
Remediation-specific legacy admission reasons use fixed native exits 99–108, respectively:
`legacy_candidate_refused`, `legacy_authority_refused`, `legacy_trust_refused`,
`legacy_origin_refused`, `legacy_payload_shape_refused`, `legacy_system_path_refused`,
`legacy_profile_refused`, `legacy_dependency_shape_refused`, `legacy_retained_history_refused`,
and `legacy_relation_retention_refused`. Their meanings are owned by
[embedding operational guardrails](../EMBEDDINGS.md#operational-guardrails).
Each survives operation-bound journal retention, cleanup and same-operation terminal reconciliation;
unexpected/private failures retain the generic fail-closed classification. These diagnostics grant
no repair, admission, retirement or acceptance authority, and cannot authorize rewriting protected
history or replaying a failed operation. Parent-owned fresh DEV-to-TEST acceptance remains separate.
The CLI's private exit remains 79 with an allowlisted JSON reason; bootstrap maps that reason to
the fixed native code, and the deploy wrapper/supervisor retains only its exact allowlisted marker.
Provider generation retains `embedding_generation_failed`. These classifications expose no source
paths, IDs, content, metadata values, embeddings or provider diagnostics. Fresh Product readiness
and strict index doctor remain mandatory after reconciliation and missing-only repair, before activation.
Ordinary service recreation and the existing final Data health, version, UI and receipt gates
still follow this step. Ordinary API startup clears the selector and retains migration→uvicorn.

The producer has a two-hour bound; its Docker CLI has sixty additional seconds. Timeout or a
normal termination signal stops
the owned process group. Before restarting any runtime writer, cleanup freshly revalidates the
native operation guard and proves absence or stoppage of the exact API one-shot, checking its
name, project, service, one-off flag, operation ID and target SHA before termination. Unknown
ownership or quiescence retains the target pin and pending operation. Same-ID reconciliation
also checks daemon-owned one-offs omitted by `compose ps`; it never replays activation.
When a source-projection refusal reaches startup compensation, restoring the previous pin is
not sufficient by itself: the rollback gate must observe the API, worker, and watcher as a
complete running service set before treating the runtime as restored. An API/UI-only recreate,
an exited worker, or an unavailable service census leaves the operation pending; it cannot be
reported as a healthy rollback or as candidate acceptance. The explicit, host/controller-owned
TEST recovery path is:

```text
python3 -m app.ops.postgres_deploy_host test <candidate-revision> \
  --automatic --image-digest sha256:<published-image-index> --existing-secrets-only \
  --recover-test-source --failed-operation-id <failed-operation-uuid> \
  --authority-cutover-binding <qualified-binding-id> \
  --authority-cutover-root <qualified-existing-source-root> \
  --authority-cutover-ownership-root <qualified-existing-ownership-root>
```

It accepts only the authenticated pending TEST deployment operation, the exact candidate
revision/digest, and the qualified authority tuple. The retained failed plan is reconstructed
from that operation's private journal binding: it must be a non-automatic TEST authority-cutover
plan whose revision, services, and consumers match the separately authenticated automatic successor
plan. The automatic successor always carries its authenticated image digest; a retained failed
cutover may omit a digest, while any retained digest must match that successor. Its forward-only acknowledgement remains an authorization on that retained failed
cutover; the automatic successor keeps acknowledgement disabled. The successor is a distinct automatic
plan without an embedded authority cutover; the failed cutover is never replayed as the fresh
deployment. The VM-side reset refuses PROD/DEV, candidate/operation/authority/ownership/journal/
lock drift, and concurrent or non-quiescent writers; after the journal is terminalized as failed,
it removes only the derived TEST volumes.
Embedding identity/model preflight refusals that occur before writer drain are not reset-eligible;
they remain ordinary admission failures.
The external `pkm-test_pgdata` volume is recreated as an empty, exact managed volume and
qualified against the configured data directory before the reset is marked complete; the
instance-state authority volume is preserved, and only the derived `pkm-test_runtime-tmp` volume
is removed for normal Compose recreation. For the historical total-loss case, the explicit
`--reconstruct-missing-instance-state` flag runs after that exact reset and before the fresh
successor: it authenticates the completed original reset and the distinct terminal failed automatic
successor, allocates a third operation ID for the new candidate, and consumes the existing
host-global ownership ledger/key plus proof-bound owner inventory. That inventory must cover the
exact active TEST lease set. A read-only runtime-UID preflight authenticates the complete ledger and
records its digest before any receipt, volume, or Compose effect; later boundaries recheck strict
stopped-writer state and the same digest before writing only dormant, inactive-fenced registry state.
A controller proof is live authority only while its native PID, start token, and execution namespace
still match; the preflight re-observes all three and refuses stale controller evidence without mutation.
A pending ownership-key rotation refuses byte-for-byte at this preflight; it is never recovered or
deleted by the read-only path. The
VM's single-slot native request journal authenticates only the current terminal failed successor;
reconstruction does not require it to retain the original reset binding after rollover. Instead,
the private completed reset disposition must match the host recovery marker's retained reset
request by source operation ID, revision, image digest, authority tuple, and runtime surface before
the successor-bound journal can authorize the new candidate.
container receives the host ownership directory through the fixed `/app/instance-ownership` bind
mount; the host ownership path remains part of the authenticated authority tuple and is never
replaced by path inference. The host recovery marker carries separate reset and reconstruction
evidence, so an older source-reset-only `ready` marker cannot skip this producer. The host writes
its recovery marker only after the VM has accepted and completed the exact reset; therefore a
failed-plan/successor mismatch leaves no misleading local marker. A retry may repeat the remote
read/repair because the VM disposition and failed operation are idempotent; a retry with a registry
transaction journal uses the canonical store recovery path before validating the byte-identical
result. On a genuinely new named volume, the producer first runs the existing root-owned
permission-only one-shot only after that preflight, then drops to the configured runtime UID. Both
permission and producer one-shots pin `APP_IMAGE_TAG`/`APP_IMAGE_DIGEST_SUFFIX` to the authenticated
new candidate rather than the ambient channel image. The supervisor validates the authenticated ownership directory against that runtime UID
and accepts only the root-to-runtime private recovery-receipt handoff, keeping a retry readable after
permission preparation without broadening the checkpoint's authority. The same command then
runs the normal candidate deployment gates. It never resets the source vault, identity,
ownership authority, or production state, and local reset scripts, direct host repair, source
healing, and direct SQL remain invalid substitutes. This repository support and its deterministic
tests do not establish live TEST recovery; parent-owned live qualification remains separate.
Existing migration markers, forward-only target retention and rollback floors still apply.
This is repository support and deterministic proof; live DEV/TEST/PROD corpus qualification
and functional acceptance remain separate operator work.

Before the first mutable step—and during `--dry-run`—the deploy entrypoint performs a read-only TTS
configuration preflight against the generated runtime-env file selected by the channel deploy
configuration. The canonical generator builds the whole file in a same-directory temporary and
atomically replaces the live path; preflight opens and parses one immutable snapshot and fail-closes
read or parse failures. It never sources, rewrites, or prints that file. `TTS_ENABLED` is pinned over
any caller-shell value and must be unset or exactly `false`/`true`; an enabled channel also requires
`TTS_HOST_ROOT` to classify as an accessible absolute directory outside the repository. The same
validated snapshot is forwarded in the Compose process environment to the existing `/data/tts`
mount and `TTS_ENABLED` binding, never in command arguments and never by passing the runtime-env
file as Compose's CLI `--env-file`. The bind sets `create_host_path: false`, so disappearance after
validation fails instead of creating an empty host directory. Governed Compose child output is
captured privately: only validated container IDs needed by internal probes may cross the wrapper,
while other successes stay quiet and failures emit a fixed redacted receipt. Status and failure
output therefore contains selector names, boolean state, reason code, path class, and fixed command
result only. Disabled/unset channels use the tracked empty `config/tts-disabled` fallback and require
no machine-local TTS root. The check is deploy-only: rollback clears stale caller TTS selectors,
pins the disabled fallback without validating the missing root, and remains unconditionally
reachable through its existing contract.

The HAR-03 archive gate is opt-in for production. When the channel-local `.env.prod.local` file
does not declare `HEIMDAL_ARCHIVE_METADATA_FILE` (and no ambient declaration is supplied), the
deploy/startup preflight reports `not configured` and continues; the current prod release does not
need an archive volume. Once archive metadata is declared, the same preflight remains fail-closed
and requires the already-mounted, identity-verified volume before any prod mutation. A present but
malformed or unreadable channel config is also fail-closed and is never treated as absence. Archive
operations themselves continue to fail closed without a verified binding.

The numbered procedure below describes full activation. The explicit text scope
above retains foundational steps 1–3 and uses its bounded startup/observations.

1. **Pin the ref.** Resolve the commit SHA to deploy and its already-built image tag (`ghcr.io/<owner>/pkm-app:<sha>`). For `prod`, the SHA must be the one authorized by the promotion-plan contract in `docs/RELEASE_CHANNELS/README.md` (the `stable`-ref decision; see also #2527). Update the channel's deploy-pin file to that tag.
2. **Migration gate (classification for every channel; operator acknowledgment for prod).** Diff the migrations between the currently-running SHA and the target SHA and classify each per `docs/RELEASE_CHANNELS/DEFINE_MIGRATION_REVERSIBILITY_CLASSIFICATION.md`. Record reversible and forward-only migrations in the deploy receipt for every channel. A forward-only classification describes recovery behavior; it does not by itself require an operator decision for `dev` or `test`. On every PROD deploy, a read-only pre-writer-stop probe runs the resolved candidate image's migration graph against `pkm-prod/app`; an explicit, target-bound operator acknowledgment is required before writer stop only when that live database has a pending forward-only migration. Changed classification metadata for an already-applied migration remains in the receipt but does not by itself require an acknowledgment. Reversible migrations proceed under the standard gate. DEV/TEST retain their channel-scoped migration and recovery behavior without inheriting PROD's acknowledgment gate.
3. **Quiesce/finalize instance state, then execute changed migrations.** Pull the pinned image. For a deploy, `scripts/deploy_channel.sh` runs the instance-state deployment producer before migration execution: it holds the host-global fence and derives the stop set from every enabled Compose service with `depends_on: db`, excluding only the unique `run_migrations.sh` authority. The same host-wide inventory also detects native DB/outbox processes. Before ledger migration, floor admission validates the derived fence plan and any existing floor receipt. On a retained host whose authenticated ownership ledger is still schema-v1, admission uses the proved host inventory and existing registry-consistency seam before writing the floor. For a populated registry, the complete owner inventory must exactly match the registered bindings and authenticated ledger fields; missing, extra, or mismatched owners fail closed before the ledger or registry is changed. When the schema-v1 ledger contains retired bindings, the quiescence-bound receipt also carries host-captured root and ancestor identities. Each row must match its registry tombstone or authenticated transfer lineage; missing, replaced, extra, or mismatched retired roots stop before migration. The receipt digest and stable two-probe comparison cover these rows. An exact match may converge the ledger to the current schema, and this operation never activates registry authority. If interrupted after redundant v1-journal cleanup but before the atomic v2 write, the original v1 ledger remains retryable under the same fences. If interrupted after the v2 write and journal cleanup but before floor recording, retry still requires a fresh quiescence proof and digest-bound live-owner inventory. Current v2 inventory need not reconstruct historical retired roots, but registry tombstone paths and any transfer lineage must still match the authenticated ledger. A committed v2 ledger with a surviving v1 rotation journal is checked against the current registry and complete owner inventory before that journal is consumed; an unmatched journal remains fail-closed. The procedure then records the irreversible `minimumRuntimeSchema: mvr-05` floor and its fence receipt before finalizing the protected instance-state boundary, stops every runtime writer again, and runs the target image's one-shot migration service before any target runtime is recreated. When the migration diff is non-empty, the executor writes a durable pending-migration marker before mutating the pin. If the live PROD probe finds pending forward-only work with an empty diff, it also writes the marker and runs the explicit migrator so the same-target retry path retains that migration epoch. The marker binds the source SHA (or explicit no-baseline sentinel), target SHA, and forward-only acknowledgement; it is removed only after the migration service reports success.
4. **Recreate the channel runtime.** Only after instance-state finalization and migration execution succeed, recreate the channel's API, worker, watcher, Companion UI, and gateway unit against the pinned image. Include `heimdal-capture-watch` only when the governed runtime env declares a non-empty `HEIMDAL_CAPTURE_WATCH_DIR`; otherwise stop any old capture watcher and deploy the core runtime without pulling or starting it. A configured capture watcher remains subject to the strict host-secret and health gates. `scripts/deploy_channel.sh` reads the channel's generated runtime-env reference without sourcing, copying, regenerating, rewriting, or printing it. It pins that governed reference plus the preflighted `TTS_ENABLED` / `TTS_HOST_ROOT` snapshot and parsed `VAULT_HOST_ROOT` selector into the Compose process, so caller-shell values cannot replace them and runtime DSNs never participate in Compose interpolation. For each invocation, the wrapper separately resolves, reachability-validates, and where needed translates `SIGNBOARD_ROOT`, then injects it—or explicitly clears a stale value when no valid root resolves—through an API-only Compose override document delivered via a private (mode-0600, wrapper-owned) temp file removed on return, rather than the wrapper's own stdin, so a caller piping real data into the wrapper (#4536) still reaches the container. The override document itself carries no operator path or secret — only the bare `SIGNBOARD_ROOT:` key, whose value Compose forwards from this governed shell's environment — so writing it to a temp file does not weaken the runtime env ownership boundary. This leaves the runtime env and its `VAULT_ROOT` / `VAULT_HOST_ROOT` binding unchanged; `docs/AGENT_ISSUE_DISPATCHER.md :: Local visual Signboard` owns the detailed resolution, translation, and fail-visible no-vault contract. For ordinary deploy-selected Compose overlays, when the governed vault selector is already reachable through the base same-path `/Users` or `/Volumes` mounts, deploy and rollback append `docker-compose.full-host-vault.yml` and bind runtime selectors to that one container path; they do not add the duplicate legacy `/app/vault` mount. That selected-root bind is runtime-only: it is writable for `api`, `worker`, `watcher`, and `heimdal-capture-watch`, while `instance-state-init` receives no selected-vault mount. The explicit MVR-01C authority-cutover command is the qualified exception; it mounts the already-authorized `MVR01C_ROLLBACK_VAULT_ROOT` read-only at `/app/selected-vault` for that command only. During fenced instance-state admission, only the registry-consistency path may migrate authenticated schema-v1 ownership state to schema v2: it authenticates complete owner fields against the registry/inventory and proves either the full legacy/converged chain or the stable `/Users`/`/Volumes` ancestor segment before replacing only ancestor fingerprints. Direct loads, malformed, unknown, inaccessible, or unauthenticated state refuse without rewriting the ledger or key. Other explicit sources retain `docker-compose.legacy-vault.yml` compatibility. TEST appends `docker-compose.test-vault.yml` last so its watcher is activated against whichever one container path the access overlay selected. With no explicit vault, no vault overlay is selected and the base+channel no-vault posture remains intact. Because routes load at container start, the recreate—not a file update—is what makes new code live. Recreate API and gateway together so they never diverge in version.
   For that schema-v1 convergence, “authenticated” means complete mutable owner fields match the registry and proof-bound host inventory, and the ancestor chain matches either the host-captured legacy inode chain, the complete HMAC set for every canonical path ancestor in that same inventory with exact cardinality, or the key-authenticated stable `/Users`/`/Volumes` segment. In mount-blind MVR-05, a complete path-bound chain is consistency evidence only and still requires the channel, binding, sealed root, and root fingerprint to match; it does not create ownership authority. A partial, altered, mixed, or merely hex-shaped chain refuses before any ledger or key rewrite.
   On Linux hosts, a canonical selected vault nested beneath `/srv` selects the same full-host overlay at its exact path; the wrapper does not mount `/srv` itself.
5. **Health gate: liveness first, readiness second.** Block until the channel's API `/healthz` returns `{"ok": true}` (`app/api/routes/health_contract.py`) and then require both readiness probes on the channel's ports: `/readyz` must pass, and `/api/health` must report `required_ok: true`. `/healthz` is only a liveness probe; deploy completion requires readiness evidence that startup dependencies, DB connectivity, and the deployed code path are actually usable. The gateway's own `/healthz` must also respond. A deploy is not "done" until liveness and both readiness predicates pass; a failing gate triggers §Rollback.
6. **Complete every post-mutation gate, then record the deployed SHA.** Confirm `/version` (`{git_sha, built_at}`) and the `version` field on `/api/health` report the SHA just deployed; require the fleet-model fitness check and Companion UI smoke to pass, and require capture-watch health only when `HEIMDAL_CAPTURE_WATCH_DIR` is configured. With capture unconfigured, report the gate as skipped and keep the core runtime deployable. Then record the deploy receipt (and `ops/promotions/` for prod, per the promotion contract). The successful receipt is the final gate and is not written while any earlier required gate is unresolved. This closes the loop opened by #2602: the marker is only trustworthy once the bind-mount is retired (S5) and the image artifact has been made immutable by digest pinning or explicit SHA-tag enforcement, so S5 must land before the SHA in `/version` can be treated as authoritative for what is running.

Before migration execution begins, a pending marker makes interruption recovery fail closed: a retry must target the marker's exact SHA, revalidate the recorded source-to-target migration classification and forward-only acknowledgement, and cannot deploy a different target until the marker is reconciled. After migration execution begins, a nonzero result is possibly committed even when the migration container did not report success. The executor therefore retains both the pending marker and the schema-compatible target pin rather than recreating a possibly schema-incompatible previous image. For reversible migrations, reconcile the database revision and use the governed rollback path if reversal is proved and appropriate; for forward-only migrations, prove the revision is unchanged or apply a compatible forward fix. In either case, the migration is never auto-reversed by the deploy hot path.

For failures before migration execution starts, the ordinary fail-closed recovery path preserves the failing gate's original non-zero status and diagnostics, restores the previous pin, and attempts to recreate the prior service set before returning. The instance-state fence remains in place if its finalization fails, so consumer preflight refuses restart.

#### Planned retained PATH-input vector

**State: selected target implemented and source-verified by [#6502](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6502);
native fit remains unknown.** The heading retains the selected target's existing
anchor. The preserved-input source profile above now supports empty/singleton and
two-to-four ordered PATH-only files. The [#6170 engineering disposition](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6170#issuecomment-6534813553)
selected this conditional extension instead of a separate fit observer. Source
verification is separate from exact-image delivery, DEV/TEST qualification and
parent acceptance; none of those native outcomes is established here.

The implementation preserves empty/singleton behavior and accepts at most four
selected files, all satisfying the existing PATH-only profile. Four is a fixed
public engineering bound, not an observed native count or a resource-derived
maximum. Validate the complete exact typed vector before content reads; retain its
original order. Keep the existing two instance/template parent forms and basename
grammar/length. Repeated full paths, repeated basenames, aliased file identities,
unsupported entries and any incomplete subset must refuse. No native refusal may
dynamically widen this bound or select a different profile.

Every selected file must retain the existing protected no-follow ancestry,
same-mount identity, exact ownership, single-link regular-file, non-executable,
read-only and non-inheritable checks. Every input and its ancestry must remain
disjoint from the complete control/application/launcher/backup and target-parent,
staging and restoration footprint. All selected members must be treated as files
in both retained identity checks and fresh-edge reopen; scalar-only classification
in either walk is insufficient.

The accepted aggregate content ceiling is 4096 bytes, with the existing per-file
ceiling retained. Validate all selected metadata and the sum of declared sizes
before reading content. One remaining-total budget plus one sentinel byte must
bound all returned content to at most 4097 bytes per fresh verification walk,
including failure. Independent per-file 4097-byte reads do not satisfy that bound.
Growth, shrink, replacement, short reads and changed metadata refuse. Every full
file must match the existing exact two-line grammar and decode to the same sole
typed loaded PATH assignment. Different values, extra directives or sections,
resets, escaping and expansion remain unsupported. Identical assignments make the
effective PATH value independent of their precedence; they do not permit dropping
an earlier file or sorting the original vector into a new baseline.

Bind the entire vector and each file's original bytes, identity and private
projection into initial qualification, prebackup, prestop, postapply/start, closing
and same-handle restoration checks. Preserve complete loaded Environment bytes and
order, all six loaded-property checks, namespace/root/exec/import guards, early and
final source provenance, writer/idle/no-write requirements and generation binding.
Credential checks remain metadata-only. Reorder/add/remove, loaded/disk disagreement
or any input drift must refuse or retain phase-appropriate uncertainty. Attempt
each original owned close once when ownership still matches; transient and retained
close uncertainty stays sticky and dominates success. Preserve exact OLD compensation,
`compensated_stopped` and the rule against closing replacement descriptors.

Descriptor admission must cover the entire selected bound. The maximum complete
path walk becomes `644 + 4 + 2 + 4 = 654`; two walks plus one transient require
`1309`. The other projection branch remains `4 + 16*(32 + 2*33) = 1572`, so that
projection maximum remains `1572`. This does **not** prove unchanged total demand:
`_source_descriptor_peak` separately adds the path bound to its handle/transient
and handle/source-inventory branches. Verify all three admission branches and
subtract only the path descriptors actually retained at preparation. Partial open,
metadata, read and close failures must remain inside the admitted envelope.

The source proof exercises the existing production selector/configuration,
`_NativePorts`, verified-candidate RPC/manifest and compensation seams for both
DEV and TEST. Cover empty/singleton regression, two/four successes, five inputs,
duplicates/aliases/both parents, aggregate 4096/4097, every file index's failures,
all loaded-property changes, vector/content/identity/mount drift, full effect
disjointness, all descriptor-peak branches and original-close uncertainty. Retain
public-output privacy and verified-source binding; any changed cardinality
diagnostic must correspond to this new bound without exporting a count or value.
The existing lifecycle, control-installation, transaction and source-RPC profile
tests are the executable proof seams; scalar-only passes do not qualify the vector.

No new directive/profile, general parser, path allowlist, ignored input, configuration
rewrite/removal, manager reload, principal, credential/provider or PROD effect is
part of this extension. After source and exact-image delivery, the native owner
must separately admit the changed configuration-content footprint and exact
assembled operation. Current capacity, device/preservation, before/idle/ownership,
no-write and actual profile fit must be qualified inside that transaction. A prior
observer, consumed request or source-only result cannot substitute for these gates.

## Linux channel secret provisioning

The empty-data exception is bound to the effective managed `db:5432` target and its default `app` role/channel database, without connection-option overrides. An empty local volume never proves an external or overridden target empty: these targets require real password authentication and cannot bootstrap a new BWS password. External-target authentication and activation never start or stop the unrelated local database. The supervisor binds the Compose topology to the same effective target. For external targets, the dedicated overlay removes only local `db` dependency edges and excludes its service/volume from the selected graph, while preserving migration, instance-state, and provider dependencies. Ambient profiles cannot re-enable the excluded database; the inherited worker guard refuses a missing or mismatched topology selector before provider access. The governed BWS prod outbox-retry preflight uses the same file-aware resolver and host endpoint translation; invalid or missing file/connection configuration blocks deployment before pins or Compose mutation. After connection resolution, the existing #3903 policy for genuinely unavailable databases or queries remains in force, including first initialization; a successfully queried terminal-pending row blocks deployment. Legacy non-BWS behavior is unchanged.


BWS-04 adds a governed Linux adapter around the existing channel deploy, migration, writer, and
pin machinery. It does not authorize a live deploy or replace promotion/migration acknowledgement.
Mac Keychain deployment remains unchanged. BWS-03 / #5679's repository token-push command was
delivered by PR #5732; the #5667 receipts #6114638077 and #6114724380 verify active encrypted
reader credentials and matching receipts on all three channel VMs and retirement of the unused
generic helper/token. Parent #5667 stays open for complete integrated channel deployment/runtime
acceptance. Any future existing-host migration requires separate authorization. The [2026-10-11 owner receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114787299) separately accepts
Demerzel login Keychain admin-token custody plus `scripts/secrets` as the sole supported normal
writer, with human Organization Owner break-glass and deliberate same-user bearer use as an accepted
residual. No separate writer daemon or shared fencing is required for this one-owner setup; reassess
before extra operators/controllers or prod secrets requiring confidentiality.

### Proposed dev/test producer and bootstrap qualification map (Issue #5855)

The following is the value-free repository path to qualify before any live operator action. It is a
proposal only; the linked tests prove repository behavior with fake or redacted evidence and do not
prove BWS permissions, token installation, host cleanup, deployment, or live channel health.

| Journey stage | Actual producer / entrypoint | Required preconditions and coupling | Checked-in evidence and remaining gap |
| --- | --- | --- | --- |
| Identity and selected-consumer preflight | `scripts/secrets check <dev\|test> --consumer <name>`; `python3 -m app.ops.host_secret_bootstrap --provider bws --check --channel <dev\|test> --consumer <name>` | Explicit channel and provider; `config/secrets/host_secret_contract.json` allowlist; reader credential at the declared systemd credential path; selected project/consumer binding; no child command for `--check`. | `tests/ops/test_secret_admin.py` selected-set/optional/malformed checks and `tests/ops/test_host_secret_bootstrap.py` scoped identity, token-file, redaction, and lock tests. The live receipt #6114638077 verifies both existing reader scopes and the exact MARR binding; integrated channel acceptance remains #5667. |
| Normal writer / missing-copy recovery | `scripts/secrets import <channel> <secret> --stdin`; `SecretAdmin.import_stdin` through `HostSecretController` | Value arrives only on stdin; the controller lock is held; both project pre-states or absence tombstones and the prepared operation record are fsynced before the first provider write; shared values are read back before terminal commit. | `tests/ops/test_secret_admin.py` stdin, parity, history, partial-failure, and unknown-outcome tests. The normal-writer and human break-glass model is accepted by the 2026-10-11 #5667 owner receipt; operation-specific live evidence remains required. |
| VM reader-token recovery | `scripts/secrets push-token <vm>`; the `bws_token_push` actions (`token-push-inspect`, `token-push`, `token-push-worker`, `token-push-status`) via the installed `yggdrasil-bws-deploy` launcher | Existing target mapping; root-owned supervised launcher and systemd credential contract; stdin-only token handoff; same operation ID, generation, per-channel lock, and durable remote terminal receipt; no SSH-session ownership assumption. | `tests/deploy/test_secret_token_push.py` covers stdin/redaction, generation, lock, worker, systemd binding, and terminality. The live receipt #6114638077 verifies active encrypted reader services and matching pointers on all three channel VMs; integrated deployment/runtime acceptance remains #5667. |
| Existing-password dev/test deployment | `python3 -m app.ops.postgres_deploy_host <channel> <revision> --existing-secrets-only` | Existing selected PostgreSQL password must pass host and VM checks before remote or local mutation; request mode is journal-bound before RPC; no BWS bootstrap is allowed; promotion/migration acknowledgement and target identity still come from this document and release-channel owners. | `tests/deploy/test_deploy_channel_script.py` and `tests/deploy/test_deploy_channel.py` cover preflight ordering, file-backed secret use, and target coupling. Live VM/Compose readiness remains #4913 and #5667. |
| Interrupted existing-secrets-only deployment | `python3 -m app.ops.postgres_deploy_host <channel> <exact-request-revision> --existing-secrets-only --reconcile-pending [--ack-forward-only]` | Use the revision and forward-only acknowledgement from the exact persisted request. The authenticated same-ID RPC refuses a live worker, mismatched request or receipt, held channel lock, malformed lock state, or non-quiescent Compose state, including a still-running `migrate` or `instance-state-init` one-shot. It records `failed` only after the worker ended and the existing lock is acquired; reconciliation changes no pin, migration marker, container, database, vault, or BWS value. | `tests/deploy/test_deploy_channel_script.py::test_failed_bws_activation_reconciles_only_after_worker_and_channel_quiescence`, `::test_failed_bws_activation_reconciliation_preserves_ambiguous_state`, `::test_linux_quiescence_waits_for_one_shot_compose_services`, and `::test_host_reconciles_matching_failed_bws_deploy_receipt` cover the receipt and refusal boundaries. |
| Exact-ID unknown deployment fence | `python3 -m app.ops.postgres_deploy_host <channel> <exact-request-revision> --existing-secrets-only --reconcile-unknown-pending --operation-id <id> [original plan flags]` | DEV/TEST only; exact pending `deploy` ID, original plan matching any retained per-ID request, `allow_bootstrap=false`, and no cutovers. Host lock stays held through native fence and host projection. Native supervisor mutex, existing channel lock, ended worker/thread, quiescent Compose and one-offs, and durable ID tombstone are mandatory. The tombstone records the exact lock identity so retry retires only that lock; a later operation's lock is preserved. Mismatch alone proves nothing. Result is `unknown`, never success/failure/rollback/no-effects; the fence leaves latest channel slots unchanged and same-ID replay is refused. A fresh ID may supersede only that exact tombstoned predecessor; the old request and tombstone remain, and no terminal receipt is invented. A different unfenced nonterminal latest ID continues to block admission. If any predicate is unavailable, remain pending and report its finite, value-free `missing_predicate`. | `tests/deploy/test_deploy_channel_script.py::test_unknown_deploy_reconciliation_fences_exact_id_without_newer_terminal`, `::test_unknown_deploy_reconciliation_refuses_unproven_or_out_of_scope_state`, `::test_reconciled_unknown_deploy_is_idempotent_and_cannot_replay`, `::test_unknown_fenced_latest_allows_fresh_id_without_terminalizing_old_id`, `::test_unknown_fenced_interrupted_request_preserves_prior_terminal_and_allows_new_id`, `::test_unknown_fence_retry_preserves_a_later_operation_lock`, `::test_unknown_deploy_fence_retry_retires_lock_after_durable_tombstone`, and `::test_host_reconciles_unknown_deploy_only_after_exact_native_fence` cover the fence and refusal boundaries. |
| First initialization / recovery | The same host entrypoint without `--existing-secrets-only`, supervised by `scripts/postgres_deploy_service.py` and `app.ops.postgres_deploy_linux` | Only an actually empty managed database directory qualifies; agent-host and VM locks are acquired in order; absence tombstone and prepared ID are durable; one generated value is written and marker/readback verified before deployment-state mutation. The host config JSON is opened as a root-owned regular `0600` file with `O_NOFOLLOW` and a single-link check; its configured runtime-env reference must be absolute and regular. Pending-marker parsing rejects symlinked, non-regular, unreadable, or malformed markers on the Linux preflight, while an absent marker is the documented no-pending baseline. Generated runtime env is published through a private temporary file and rename. The managed root/data paths must be absolute and non-symlinked; the source directory must be an absolute root-owned `0700` tmpfs path, and the password source must be root-owned `0440` with the configured service group; the file-backed consumer map must match. | `tests/deploy/test_deploy_channel.py::test_postgres_secret_source_uses_root_only_tmpfs_and_service_gid`, `::test_postgres_secret_is_readable_by_configured_non_root_service_user`, `::test_bws_runtime_export_produces_only_credential_free_database_defaults`, and `tests/ops/test_host_secret_bootstrap.py::test_runtime_secret_reader_rejects_unsafe_files` cover related source/runtime-file protections; `::test_missing_bws_access_token_file_fails_before_provider_request` covers token-file fail-closed behavior. No focused test currently exercises the Linux host-config JSON, pending-marker symlink branches, or atomic runtime-env publication; that qualification gap remains with #5667/#4913. |
| Channel wrapper / end-to-end acceptance | `scripts/deploy_channel.sh <channel>` with `scripts/export_runtime_env.sh` and the BWS guard | Request-bound candidate and migration acknowledgement; explicit channel environment; `/etc/yggdrasil/bws-deploy/<channel>.json`; selected capture-watch/raw-migration consumers; BWS guard before temporary state, pin, or Docker mutation; first healthy release and rollback receipts remain authoritative. | `tests/deploy/test_deploy_channel_script.py` and `tests/deploy/test_deploy_channel.py` cover ordering and failure isolation. Startup receipt and immutable target coupling remain #4913; TARS host/executor qualification remains #5052. |

The concrete qualification follow-ups are therefore existing authorities: #5667 owns the remaining
integrated channel deployment/runtime acceptance and reassessment of the accepted normal-writer
residual; its receipts already verify entitlement, existing reader scopes, MARR binding, and active
VM reader credentials. #4913 owns startup/target receipt gating and first-healthy-release/rollback
acceptance; #5052 owns the TARS host and Linux executor boundary. No new registry, dashboard, or
duplicate implementation issue is needed. The request-bound migration acknowledgment at
`816cb6f3a3569e145d28701851fc2b067cf7c627` remains a prerequisite and is not replaced by this map.

The designated agent-host entrypoint is `python3 -m app.ops.postgres_deploy_host <channel> <revision>`.
It uses the same BWS controller lock as import/check before selected-consumer checks. DEV/TEST
deployment checks read only the selected project's value for shared identities; the generic admin
check/import path retains its two-copy parity behavior. The entrypoint then
contacts only `ygg-<channel>` with value-free requests. For a Product deployment that may only read
existing BWS values, pass `--existing-secrets-only`. The selected checks still run; a missing
PostgreSQL password refuses before any RPC or remote deployment mutation. The host operation journal
binds this mode before the first RPC, so a same-ID retry cannot switch into bootstrap. This read-only
deployment does not require the BWS writer-qualification receipt. If first-init bootstrap is
explicitly allowed and the password is missing, the owner-installed `qualification.json` remains
required before the first RPC; it must be owner-only (`0600`) and record the exact `controller` path,
`sole_writer_approved: true`, `credentials_restricted: true`, and a `live_receipt` comment on #5667.
The `controller` is the exact `HostSecretController.directory` path, not an executable identity.
For this accepted one-owner setup, the existing `credentials_restricted` field records Demerzel
login Keychain custody and the supported normal-writer policy; it does not attest executable
confinement or an inability of same-user code to retrieve the bearer. The `live_receipt` may cite the
2026-10-11 owner normal-writer acceptance above for the writer model; that comment does not create
or install the local file or supply target/action qualification. The four-field schema carries no
channel or action scope: read the referenced receipt's actual scope and the separate deployment
authority together. In particular, the [2026-10-07 receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6047225237)
was scoped to one DEV deployment and must not be treated as TEST qualification. An operational
DEV/TEST receipt must bind the actual authorized target/action before its evidence reference is
updated; a schema-valid boolean or comment URL alone is not that proof. No CLI flag creates this
approval. The admin token remains on Demerzel. Retain locks, parity
checks, history, pending unknown outcomes and matching terminal receipts; this acceptance does not
complete broader deployment/runtime qualification.

After a host session restart, the validated deployment plan selects the BWS metadata route.
For DEV/TEST, the host uses only `BWS_ORGANIZATION_ID` and `BWS_NON_PROD_PROJECT_ID`; when
either selected field is missing, it reads only the selected channel's installed canonical file
from `ygg-dev` or `ygg-test`. Any supplied selected field must match that file. When both selected
fields are explicit, no metadata SSH read is needed. The DEV/TEST route does not inspect
`BWS_PROD_PROJECT_ID` or contact `ygg-prod`. For example,
`python3 -m app.ops.postgres_deploy_host test <authorized-revision> --existing-secrets-only`
needs no metadata exports when the protected TEST source is available.

PROD deployment and complete administrative callers retain the full three-ID configuration path.
That path continues to validate the organization and both configured projects. Target BWS admin
sessions verify each configured project with the SDK's `projects().get(project_id)` response,
checking its exact ID, canonical name, and organization before requesting secret values.

The installed-metadata fallback uses only strict host-key SSH, noninteractive sudo, and a bounded
read-only Python reader with a 20-second timeout for the selected alias. It checks root-owned,
non-writable, nonsymlink directory ancestry and a root-owned, single-link, regular `0600` channel
file no larger than 64 KiB. It accepts only the existing channel-config fields and returns only
organization/project metadata. Unavailable SSH, unsafe files, malformed or unexpected output, and
conflicting selected fields refuse before operation admission with the existing value-free
diagnostic. Metadata stays in process memory; the fallback does not load runtime env or token files,
mutate `os.environ`, persist configuration, or contact BWS.

The admin SDK's `secrets().list(organization_id)` remains an organization-scoped identifier-metadata
query. Before `secrets().get()` reads a value, the host filters for the exact organization, logical
identity, and single selected project binding. A DEV/TEST host deployment reads only its selected
non-prod copy for shared identities; generic shared-secret administrative checks and imports retain
their two-copy parity contract. Keychain authentication, selected-consumer checks, the host
controller, VM journal/lock, exact request reconciliation, existing-secrets-only mode, and
bootstrap/prod acknowledgment gates retain their existing authority. Repository tests establish
this recovery path; live channel qualification remains with #5667.

When such a deployment remains pending after its supervised worker has ended, first use
`--reconcile-pending` with the same operation ID, exact request revision, original
`--ack-forward-only` choice, and other original plan inputs. It asks the remote supervisor for
authenticated terminal evidence under that ID. Ordinary same-ID `prepare`, `activate`, or `join`
requests return only the exact retained operation result; an unknown-fenced ID is refused. A
`failed` receipt means deployment was not verified and effects may need the normal deployment
reconciliation; it does not mean rollback or absence of effects.

If the host's exact pending deploy ID has no terminal result and the current channel receipt or
request names another ID, the mismatch proves neither ordering nor terminality. The owner may use
`--reconcile-unknown-pending` only with the original, exact plan and operation ID, and only for an
existing-secrets-only DEV/TEST deploy with no authority or principal cutover. Keep the host journal
lock through the native call and host append. The native supervisor serializes admission, checks the
exact in-memory worker/thread, acquires the existing channel lock, and verifies Compose and owned
one-off quiescence. It then durably records an ID-bound `unknown` tombstone, including the exact
channel-lock identity, before releasing that lock. Any retained per-ID request must match the supplied
plan. This writes a host-only
`reconciled-unknown` projection; the outcome remains unknown and is not deployment acceptance,
success, failure, rollback, or proof of no effects. It does not replace the current channel request
or receipt, infer chronology, or change pins, migrations, services, database, vault, or BWS values.
If prior per-ID history is absent, the tombstone records only this new exact-ID fence and supplied
plan; it does not claim that a prior request or receipt existed.
Every later `prepare`, `activate`, or `join` for the tombstoned ID is refused. A new operation may
replace an exact tombstoned latest request only after verifying the tombstone; it preserves the old
request and does not fabricate a terminal receipt. A separate unfenced nonterminal latest ID still
blocks admission. On retry, cleanup compares the saved lock identity and leaves any later operation's
lock untouched. If the original plan,
worker/thread state, channel lock, one-off census, or replay fence cannot be established, leave the
host operation pending and report its finite, value-free `missing_predicate`. After fencing, a
separate fresh deployment uses a new ID and passes the regular candidate, migration, backup, and
health gates; same-image DEV-to-TEST adoption remains the owner's separate acceptance step. This
repository change does not install or restart the VM supervisor. A live call requires the approved
source-installation path to load this implementation first; if its exact writer and authority
preconditions are unavailable, leave the operation pending rather than bypassing that gate.

The normal HOST SSH calls (`prepare`, `activate`, `join`, `reconcile-failed`,
`reconcile-unknown`, and `prove-absence`) each allow at most 65,536 request bytes, including
the JSON newline, and 65,536 stdout bytes across the complete exchange. These match the
existing guest request-line and normal RPC response limits; stderr is independently counted
and discarded with the same 65,536-byte ceiling. Oversized requests refuse before launch.
A monotonic 60-second deadline covers local child setup, nonblocking input writing, output
draining and child exit, allowing 25 seconds beyond the guest's existing 35-second normal RPC
timeout (its supervised worker wait is 25 seconds). Activity cannot extend this deadline.
Local cleanup closes invocation-owned pipes/selector and kills/reaps only that SSH child,
with a separate 5-second budget: the exchange and cleanup budget is 65 seconds. Setup, IO,
timeout, overflow or incomplete cleanup fails closed with value-free diagnostics and no
automatic resend or new operation ID. Local exit or cleanup does not prove remote ALL-close,
remote terminality, or that an old sender/worker cannot act later. The original HOST operation
stays pending until the existing exact native evidence permits reconciliation; valid exit-78
unknown-fence predicates remain typed refusals. Source delivery does not establish installed
caller qualification or live DEV/TEST acceptance, which remains with #6170.

The root-owned `config/systemd/yggdrasil-bws-deploy@.service` and installed
`scripts/postgres_deploy_service.py` launcher supervise VM work independently of SSH. Operator setup
runs `sudo scripts/install_bws_deploy_runtime.sh` from the checkout. That idempotent command
requires Python 3.12 or newer, creates or updates `/opt/yggdrasil/bws-deploy-runtime` from the
pinned `requirements-bws-deploy.txt` manifest, imports the BWS SDK, PostgreSQL driver, YAML, pytest,
Playwright, Linux supervisor, and the real retrieval-tuning module through that runtime, then
provisions Playwright's matching Chromium headless shell with `playwright install --only-shell
chromium` in `/opt/yggdrasil/bws-deploy-runtime/browsers`. Setup runs the unchanged mandatory
Companion browser preflight: actual `chromium.launch()` and collection of the exact
`tests/companion_ui/test_companion_ui_live_smoke.py` command. Collection retains the intentional
unset-URL module skip and refuses an empty/deselected collection without that skip. The explicit
tuning import covers the existing live pytest fixture's import closure without changing the fixture
or running live smoke. Only after every check passes does setup install the root-owned launcher at
`/usr/local/libexec/yggdrasil-bws-deploy` with the matching interpreter path. The service and RPC
launcher use that interpreter; it is one shared runtime for the host's dev, test, and prod channels.
The canonical service keeps `StandardOutput=null` and `StandardError=null` so raw SDK and child
streams never become journal entries. A failed deploy child's finite allowlisted stage and
class (`stage=<stage> class=<class>`) are sent directly to
`/run/systemd/journal/socket` as one nonblocking native
datagram containing only `MESSAGE`, fixed `PRIORITY`, and fixed `SYSLOG_IDENTIFIER`. The class is
one allowlisted code, else `command_failed` (#6823): `source_projection` has its own reasons, and
every other stage accepts the step names of `prepare_instance_state_deployment` (for example
`writer_inventory` when the host-wide writer census is not empty, or `fence_plan`, `writer_stop`,
`deployment_prove`) and `remote_mcp_capture_failed`, `remote_mcp_retire_failed` and
`remote_mcp_restore_failed`. A missing, duplicated or unknown marker is `command_failed`. The journal
derives its trusted unit metadata; callers supply no trusted fields, raw output, arguments,
environment, endpoints, paths, or secret values. Socket absence, refusal, or saturation remains
best-effort diagnostic loss and never changes the original refusal, pending operation, lock, or
same-ID reconciliation authority. A stage and class say where a deploy failed, not why. A failed
deploy child therefore also leaves `<operation>.deploy-output.json` in the channel journal
directory (owner-only, like every journal file; #6878). It holds the last 200 non-empty stderr
lines, each at most 240 characters and at most 24,000 characters in all, after
`app.ops.deploy_output_evidence` has removed every `NAME=value` value, secret-like `key: value`
pairs, URL user info, database DSNs, known token shapes and other long opaque strings. Fixed
diagnostic codes, git SHAs and `sha256:` digests stay. That tail includes two kinds of evidence
that are otherwise discarded. First, the last 20 stderr lines of a failed governed Compose
command (`DEPLOY_GOVERNED_FAILURE_TAIL_LINES`). Second, before an automatic rollback recreates
the services, the last 40 log lines of `api`, `worker`, `watcher` and `companion-ui`
(`DEPLOY_SERVICE_LOG_TAIL_LINES`). Both default to on only for supervised operations
(`BWS_DEPLOY_OPERATION_ID` set). A failed lease release after `deployment_begin` appears there as
its warning line. `pull_channel_images` retries a failed pull once, after
`DEPLOY_IMAGE_PULL_RETRY_DELAY_SECONDS` (15 s by default), before the deploy fails at `image_pull`.
Repository tests prove the null-stream/Unix-socket boundary;
Live qualification establishes visibility and unit attribution in the existing service namespace
after an authorized host-tool update; code merge alone does not establish that proof.
Managed deployment children receive `PYTHON` bound to the running supervisor's `sys.executable`,
including the deploy shell's inherited guard and every guarded Compose call. The interpreter's bin
directory is prepended to child `PATH`, so bare `python3` inventory and Signboard calls use the same
runtime. Child `PLAYWRIGHT_BROWSERS_PATH` selects that runtime's `browsers` directory; ambient
interpreter and browser-cache selections are replaced on this managed path. The manifest reuses the
application's existing PyYAML, pytest, Pydantic/core and settings pins and narrowly pins their
required imports plus Playwright 1.63.0 (Chromium headless-shell revision 1243). No full application
or ML dependency graph is installed. This host control runtime is installed
independently of the authorized application image; updating it does not select a new application
candidate or authorize a channel deployment, credential/grant change, or migration acknowledgment.
Re-run it after changing the manifest, with no deployment operation in flight, then restart every
active supervisor instance before starting another operation. If dependency installation or its
import/browser/collection check fails, keep supervisor work idle and rerun setup after correcting the runtime issue;
the launcher is installed only after the checks pass. The setup does not install packages into
system Python or install OS libraries. Infrastructure owns prerequisite browser OS libraries;
missing libraries or an unavailable payload fail clearly before launcher publication and require
an authorized host repair. Setup never invokes Playwright's `--with-deps` or `install-deps` modes.

Operator setup then creates an owner-only (`root:root`, `0600`)
`/etc/yggdrasil/bws-deploy/<channel>.json` containing the root-owned, non-writable checkout `root`,
actual existing named-volume `data_directory`, non-root service `uid`/`gid`, `organization_id`,
channel-project `project_id`, and an absolute `runtime_env_file` path to that channel's generated
runtime environment. The service validates this path as a readable regular file and refuses a new
operation before admission if the root config changed since service startup. Apply config changes
only with no deployment in flight, then restart the service before starting another operation. The
service uses the same selected file for database inputs, active-consumer selection, and the
supervised channel deploy. The deploy shell receives it through `BWS_DEPLOY_RUNTIME_ENV_FILE`; local non-BWS
deployments continue to resolve the path from the channel pin or its existing default. The runtime
environment remains a Compose service `env_file`, never the CLI `--env-file`. The service consumes
only the project reader credential at the BWS-03
stable encrypted source `/var/lib/yggdrasil/bws-tokens/<channel>/current`. The config must name the
actual channel volume; a missing volume, foreign/anonymous existing mount, or unproved data directory
is refused. This task neither provisions volumes nor migrates retained plaintext/anonymous data.

Host and VM selected-secret preflights precede deployment mutation. Under the host lock followed by
the existing VM channel lock, the worker writes an owner-only persistent journal in
`/var/lib/yggdrasil/bws-deploy`, outside Git and tmpfs. Stages are `prepared`, `preflighted`,
`materialized`, optional `authenticating`, `activating`, then `committed` or `aborted`. Atomic file
and parent-directory fsyncs make each stage durable; a separate value-free request binding prevents
same-ID retries from changing revision or consumer scope. Reconnect joins the same worker. After
activation, the worker observes the unchanged quiescence predicate at low frequency for a bounded
startup-convergence window before starting automatic verification or writing `committed`; an
unavailable or persistently false proof remains pending. After worker loss, missing
terminal/quiescence proof stays pending; a released kernel lock is not success and does not remove
the channel admission directory.


Before a native PROD operation is bound, the worker verifies the existing host-global
ownership ledger and key at the configured path, the absolute watcher runtime file,
credential-free database selectors, the pinned deploy runtime packages, and the
current channel pin and matching pinned-image deployment receipt. It refuses missing
or inconsistent host state without creating replacement authority. Preserve the
current and previous pins, pending migration marker when present, and latest receipt
when changing tooling roots. See [Native channel host configuration](../runbooks/RUNBOOK_TARS_PLATFORM.md#native-channel-host-configuration)
for installation and recovery boundaries.

For initialized data, the candidate must authenticate to the active PostgreSQL role with real
password authentication. The probe and Compose share one effective credential-free connection snapshot:
process overrides precede deploy-pin values, then generated runtime values; within each source
`DATABASE_URL` precedes `DB_DSN`. The selected role, database, host and connection options are
preserved. Only Compose `db:5432` is translated to its channel's host-published TCP endpoint, with
`hostaddr` retaining the original host for TLS identity checks. Ambiguous container-loopback
endpoints cannot borrow a host-loopback proof and fail closed. A changed effective target during
the operation invalidates admission; both runtime DSN aliases receive the same frozen value. After preflights, a stopped database may be started alone with `--no-deps`
only after durable `authenticating`; its recovery/WAL writes count as deployment mutation. No new or
recreated migration/application clients start before authentication succeeds. Wrong-password failure
preserves a pre-existing running database, stops only a database started by the probe, and records
`aborted` only after quiescence. Unknown outcomes stay pending. First initialization alone permits
an absent BWS password, after locked empty-directory proof and durable absence/prepared history;
an ambiguous sent create cannot be retried merely because its readback is missing.

`docker-compose.bws.yml` is appended only on this managed path. It mounts
`/run/yggdrasil/postgres/<channel>/password` solely into `db`, `migrate`, `api`, `worker`, `watcher`,
and `heimdal-capture-watch`. The root-only tmpfs directory is `0700`; the file is root-owned `0440`
with the configured service GID, verified through a non-root read probe. Compose bind-mount mode
attributes are not relied on. Repeated materialization keeps the same inode and refuses a changed
value while consumers could retain an old mount. Docker auto-restart is disabled for these services:
after host boot the supervisor waits for an authorized managed start, which rehydrates before
consumers start. `ExecStopPost` removes the source only after every consumer stops and Docker is
quiescent; returning from Compose does not clean it. No persistent PostgreSQL password/env file is
created. Other declared consumer environment handoffs are private tmpfs files removed after activation.

A pending Heimdal raw-store migration rechecks its selected credential through the inherited
supervised BWS guard; it never enters the Mac-only child-launch wrapper. The migration consumer may
proceed when the key is absent, because HAR-02 locks the source table and reads the key only when
legacy rows exist. Missing-key refusal for non-empty data occurs inside the transactional migration,
which preserves the legacy schema and encrypted bytes. Configured capture-watch remains a required
key consumer.

The runtime exporter validates BWS direct DSNs before loading them and supplies credential-free
channel defaults. `DATABASE_PASSWORD_FILE` is the sole application password source, resolved in
memory by the shared app/config/DSN/Alembic/direct-client path. Candidate images must declare the
file-credential protocol before admission; every client start/recreate, including automatic rollback,
rechecks the effective pin and refuses a legacy image that lacks that protocol. Such a refused
rollback leaves the deployment pending for compatible-image recovery. The PostgreSQL
wrapper preserves upstream initialization but scrubs both password environment variables from
`pg_ctl` and the final server exec. Repository evidence uses fake values/adapters and static Compose
rendering. It does not establish installation, runtime operation, or live qualification.

## Remote MCP profile operation

ADR-0070 admits one separately enabled remote MCP profile (Claude custom connector over
OAuth, published with Tailscale Funnel). It is **off by default**: no compose file in the
repository defines a remote service, and turning Funnel on for any channel needs the owner's
go-ahead at that time (ADR-0070 §6). This section is the operator procedure once that go-ahead
exists; it never authorizes exposure by itself. Placeholders in `<angle brackets>` stand for
host-local values that stay out of the repository (host, tailnet and public DNS names, ports,
binding ids).

**Packaging.** The app image carries the MCP SDK and `mimer-mcp-sidecar` (pinned by
`mimer-mcp-sidecar/requirements.txt`), so all remote processes run from the channel's own
pinned image. `python -m app.remote_mcp.compose_overlay` renders them from the *running* API
container (`docker inspect`), because the ingress must run with exactly the API's image, user,
environment, mounts and network, and the deploy wrapper assembles those from transient inputs.
The result is one self-contained compose file in the API's compose project:

| Service | Process | Listener | Mounts from `<state-dir>` |
| --- | --- | --- | --- |
| `remote-ingress` | instance-state preflight, then `app.api.remote_ingress` | Unix socket `run/ingress.sock` only | `grant/` (ro), `run/` |
| `remote-mcp` | `app.remote_mcp.entrypoint` | host loopback `<public-port>` (Funnel backend) | `oauth/`, `grant/` (ro), `credential/` (ro), `run/` |
| `remote-consent` | `app.remote_mcp.oauth_http --surface tailnet` | host loopback `<consent-port>` (Serve backend) | `oauth/`, `grant/` (ro) |
| `remote-admin` (profile `remote-admin`, one-off) | `python -m <owner CLI>` | none (`network_mode: none`, no log driver) | `grant/`, `credential/`, `oauth/` |

`remote-mcp`, `remote-consent` and `remote-admin` drop all capabilities, set
`no-new-privileges` and run with a read-only root filesystem. The renderer refuses a relative
state directory, privileged ports, a container that is not the running `api` service of a compose
project, an API without an explicit non-root numeric user, an image not pinned by digest, a
missing `PKM_ENVIRONMENT`, host or no networking, or an unsupported mount type. `<state-dir>` is
one absolute host directory, mode 0700, with the subdirectories `grant/`, `credential/`, `oauth/`
and `run/` (each 0700), all owned by the API container's numeric user: the grant and credential
readers refuse a file that is not owned by the process user with mode 0600. A missing directory
fails closed. Docker host networking is assumed to be a Linux host's own network namespace.

**The rendered file holds secrets.** It carries the API's environment, including its host-secret
layer, so the renderer reads the inspect output from stdin only and writes the file owner-only
(0600) to `--out`, never to stdout. Do not write the inspect output to a file.

**Every deploy stops the remote services and restores the ones that were running.**
`scripts/deploy_channel.sh` removes `remote-ingress`, `remote-mcp`, `remote-consent` and any
`remote-admin` container of the channel project before the instance-state writer fence, before it
drains the writers for a migration or a native source bootstrap, and before it recreates the
channel services, so the ingress never writes on an old image past a migration, fence or rollback.
The fence's host-wide writer census counts their `python -m app.*` processes, so a deploy with them
still running would fail at `instance_prepare` (#6823). Before its first mutation the deploy records
which of the three services are running, with the overlay path, state directory and ports read
from the existing rendered overlay (`python -m app.remote_mcp.redeploy capture`). In the
`remote_mcp_restore` stage, after the last gate and before the receipt, it renders the overlay again
from the new running API and starts exactly those services, ingress first
(`python -m app.remote_mcp.redeploy restore`). A successful automatic rollback does the same on the
restored API. A channel where none was running is left alone: the deploy never enables the profile
and changes no grant, OAuth, credential, identity, Funnel or Serve state. A restore failure does not roll
back the app deploy: the deploy commits, journals the fixed notice
`native deployment notice: class=remote_mcp_restore_failed`, and its receipt records
`remote_mcp_restore: failed` (`restored` on success; absent where none was running). Exited remote containers are removed, not kept. When a deploy
fails and keeps its target without a rollback, the services stay removed: use steps 1 and 5.

The captured plan is also kept on the host, at
`${REMOTE_MCP_RESTORE_STATE_DIR:-$XDG_STATE_HOME/agentic-pkm/remote-mcp-restore}/<channel>.json`
(`~/.local/state` when `XDG_STATE_HOME` is unset), until a restore in the deploy or its rollback
succeeds (#6879). It holds the same value-free fields. A later deploy that finds none of the
services running uses that plan, so several failed deploys in a row do not lose the record that
remote MCP ran. A failed deploy that removed the services and did not restore them journals the
same notice next to its failure. A plan that a deploy captured but never needed, because it
failed before it removed the services, is dropped when that deploy exits. To turn the profile off
while a restore is pending, also delete that file, or the next deploy starts the services again.
The automatic rollback's completeness check reads only service, state and health from
`compose ps`, and waits within the deploy's health budget while a service is still `starting`;
every other column stays private.

**Enable (DEV/TEST qualification, after the owner go-ahead).** Run on the channel host, with the
release tree of the running image for the renderer:

1. Render from the running API: `docker inspect <project>-api-1 | python3 -m app.remote_mcp.compose_overlay --state-dir <state-dir> --public-port <public-port> --consent-port <consent-port> --out <state-dir>/remote-overlay.json`.
   `<remote>` below means `docker compose -p <project> -f <state-dir>/remote-overlay.json`; it
   needs none of the channel's compose files.
2. Grant (the authoritative kill switch, one vault binding, finite days), credential straight to
   its file: `<remote> run --rm remote-admin app.remote_mcp.grant issue --path /app/remote-mcp/grant/remote-grant.json --vault-binding-id <binding-id> --tool mimer.health --tool mimer.capture --days <n> --credential-out /app/remote-mcp/credential/remote-credential`.
3. OAuth client: `<remote> run --rm remote-admin app.remote_mcp.oauth provision --config /app/remote-mcp/oauth/oauth.json --handover-out /app/remote-mcp/oauth/handover --issuer https://<public-name> --resource https://<public-name>/mcp --authorization-origin https://<public-name>:8443 --owner-login <owner-tailnet-login> --store-path /app/remote-mcp/oauth/oauth.sqlite3 --grant-path /app/remote-mcp/grant/remote-grant.json`.
   The owner moves the client id and secret from `handover` into the Claude connector and the
   operator deletes the file before step 5.
4. Bind the remote subject to the role record: `docker exec <project>-api-1 python -m app.instance.runtime principal-add-subject --subject remote_mcp_grant --registry-path <registry-path>` (re-running principal bootstrap afterwards stays idempotent).
5. Start, ingress first: `<remote> up -d remote-ingress`, then
   `<remote> up -d remote-mcp remote-consent` once `run/ingress.sock` exists.
6. Map Tailscale on that host. First confirm `tailscale serve status` shows no existing handler:
   Funnel is per port, so any other handler on 443 would become public. Serve (tailnet only):
   `tailscale serve --bg --https=8443 http://127.0.0.1:<consent-port>`. Funnel (public) maps only
   the MCP path, both discovery documents and the token endpoint:
   `tailscale funnel --bg --set-path=<path> http://127.0.0.1:<public-port><path>` for each of `/mcp`,
   `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server` and
   `/oauth/token`. No other mapping, no inbound firewall rule. The host must not be one where
   `scripts/builderops/configure_tailnet_tls.sh` removes active Funnel.
7. Check: the discovery documents answer through Funnel; `/mcp` without a token answers 401;
   `/`, an arbitrary path and `/oauth/authorize` are not reachable through Funnel.

**Kill and rollback.** In order of authority. The grant revoke needs only the image and the
grant directory, so it works even if the rendered file is gone:
`docker run --rm --network none --log-driver none --cap-drop ALL --read-only -u <api-uid:gid> -v <state-dir>/grant:/app/remote-mcp/grant <api-image> python -m app.remote_mcp.grant revoke --path /app/remote-mcp/grant/remote-grant.json`
(the next request fails; needs no provider cooperation). Then
`<remote> run --rm remote-admin app.remote_mcp.oauth revoke-tokens --config /app/remote-mcp/oauth/oauth.json`;
`tailscale funnel --https=443 off` and `tailscale serve --https=8443 off`;
`<remote> rm -sf remote-mcp remote-consent remote-ingress` (or any channel deploy, which removes
them); `docker exec <project>-api-1 python -m app.instance.runtime principal-revoke-subject --subject remote_mcp_grant --registry-path <registry-path>`.
Local v1 use, vault content and receipts are unaffected. An image older than #6691 reads the role
record without the remote subject, so an image rollback needs no extra step.

## Promotion workflow binding

The governed executor skills for this deploy procedure are `.codex/skills/prepare-promotion/SKILL.md`,
`.codex/skills/execute-promotion/SKILL.md`, `.codex/skills/verify-promotion/SKILL.md`,
`.codex/skills/rollback-promotion/SKILL.md`, `.codex/skills/promote-to-test/SKILL.md`, and
`.codex/skills/promote-test-to-prod/SKILL.md`. Those skills decide when a channel is still in
checkout mode versus pinned-image mode and, after a channel's cutover receipt exists, route physical
execution through `scripts/deploy_channel.sh` so this document remains the owner of pin bump,
migration gate, recreate, health gate, UI smoke, and deploy/rollback receipt semantics.

Normal production advancement (#6228) requires exact current green TEST source C and immutable
image D, a durable signed functional PASS, and explicit approval of the concrete plan. Protected
stable merge M records only the approved transition from S: its PR head is C, parents are `[S, C]`
and tree equals C. It does not qualify a new image or runtime version. The existing STARTUP v2
validator may retain signed baseline S after merge only by reauthenticating that transition and
the verified local S/C/M objects; its trust, signature, freshness and revocation rules are unchanged.

`scripts/deploy_channel.sh deploy prod <C> --image-digest <D> --promotion-plan <absolute-plan>` and
`make deploy-prod SHA=<C> IMAGE_DIGEST=<D> PROMOTION_PLAN=<absolute-plan>` use that admission.
The native host CLI forwards the target-host absolute plan handle in its existing DeployPlan;
supervised preparation (including first-init bootstrap) and Linux preflight admit it before
selecting or reading secrets, and activation forwards the
same C/D/plan to the script. The host must retain the approved plan and signed receipt inputs.
Normal checkout promotion refuses before the stable PR because generated M is unqualified;
actual pinned-image cutover evidence remains required. Ordinary restart and governed previous-good
rollback keep their existing contracts and do not borrow normal forward eligibility.

Admission reads GitHub through the existing operator production `gh` context: Contents read for
refs/ancestry/commit objects, Actions read for exact build and green evidence, full branch-protection
Administration read, and PR read (or the endpoint's supported Contents-read permission). Missing
tools, denied metadata or incomplete required protection refuse before secrets/effects. The
controller's existing Actions-write/Contents-read/Metadata-read client is not assumed to provide
production approval or Administration read. No client is provisioned or broadened by source adoption.
The native runtime manifest includes the signed validator's complete dependencies from existing
application pins; installation probes those actual imports before launcher publication. Existing
pinned-tooling manifest, exact distribution versions and SDK RECORD qualification remain required.

## Rollback procedure

Rollback reuses the deploy mechanism in reverse, against the previous known-good pin.

1. **Resolve previous-good pin.** Identify the recorded previous-good source/image digest from the prior deploy pin or approved plan. For prod, retain `stable-prev` as the separate ref-restoration anchor per `docs/RELEASE_CHANNELS/DEFINE_ROLLBACK_CONTRACT.md`; a generated rollback merge is not a qualified image.
2. **Migration reversal (reversible only).** Reverse only migrations classified reversible. **Forward-only migrations are not auto-reversed** — if the failed deploy applied a forward-only migration, rollback of code can still proceed, but the schema state and any data implications are an operator decision (this is exactly why step 2 of the deploy gates on forward-only ack). Vault content is immutable across rollback.
3. **Recreate against the previous pin.** Use `scripts/deploy_channel.sh rollback prod <previous-good-sha>` (or `make rollback-prod SHA=<previous-good-sha>`) for prod. It restores the recorded previous pin/digest and recreates API + gateway. No rebuild — the previous image already exists in the registry. Forward-promotion admission is not recovery authority; existing migration and runtime-floor gates still apply.
4. **Health gate + record.** Re-run the §Deploy liveness/readiness gate, confirm `/readyz` passes and `/api/health.required_ok` is `true`, and confirm `/version` now reports the rolled-back SHA. Record the rollback receipt.

Rollback is a tag-bump + recreate because images are immutable and retained in the registry — the same property that makes promotion cheap makes rollback cheap.

Once a manual rollback has selected and pinned the previous known-good target, failure handling follows the actual service state. If image pull or service recreate fails before the target service set is established, the executor restores the pre-rollback pin and recreates that service set so pin and runtime identity do not diverge. After the rollback target has been recreated successfully, a later verification-gate failure preserves that failure's status and diagnostics and retains the rollback target; it does not automatically restore the pre-rollback candidate that the operator is trying to leave. A successful rollback receipt is still withheld until every required gate passes.

## Minimum runtime schema floor (MVR-05A, shipped)

MVR-05A8 (#4582) seals the binding-keyed DB/outbox cutover at `minimumRuntimeSchema: mvr-05`.
The deployment producer discovers the current DB-client population from Compose, keeps `migrate`
as the sole migration authority, stops every other derived client, and consumes the existing
host-global quiescence proof before writing the floor. The floor is therefore durable before the
first binding-keyed migration/write. An older scalar image is not a rollback target: scalar
preflight refuses it before database or queue startup, and recovery is a compatible roll-forward.
Later deployments re-derive and prove their current client population; the initial cutover receipt
remains immutable evidence rather than a hand-maintained service list.

MVR-05A8 derives that population from the effective channel Compose graph, not the base file alone.
The deployment boundary keeps raw `config` output in a private temp file; the governed channel
wrapper may write the same redacted handoff directly. The fence receives only a mode-0600 projection
of service names, DB roles, dependencies, and the migration-runner command, never resolved
environment or mount values. Every service declares one DB role in Compose;
an added or overlay-enabled service without a role fails closed. After the declared clients stop,
the wrapper also requires two consecutive empty
`pg_stat_activity` client-session snapshots before accepting the host process proof or recording the
irreversible `minimumRuntimeSchema: mvr-05` floor.

## Minimum runtime principal floor (MVR-03, shipped)

MVR-03 (#3857) introduces a durable private delegated operator-role record and, with it, a
runtime floor that constrains which images may run. This section records the shipped floor,
the compatible rollback/roll-forward images, and the operator preflight.

**Shipped floor.** `runtimeFloors.minimumRuntimePrincipal = "mvr-03"`, written into the
existing MVR-01 `runtimeFloors` extension slot on the instance vault registry — not a second
floor mechanism. Written by `app/instance/principal_fence.py::record_principal_floor`; read
by `app/instance/runtime.py::_require_runtime_floor`.

**Cutover order (enforced, not merely documented).** MVR-03 runs inside MVR-01B's *existing*
stopped window in `scripts/lib/instance_state_deployment.sh` — the same window MVR-01C's
`authority-cutover` uses. It does not add a second drain, probe, or inventory mechanism,
because its auth producers are the same processes MVR-01B already fences:

1. The wrapper installs the durable restart fence (`deployment-begin`) and stops `api`,
   `worker`, `watcher`, `heimdal-capture-watch`.
2. `scripts/instance_state_writer_inventory.py prove-quiescent` probes production truth twice
   and `deployment-prove` binds the proof to the channel lease. On Linux, a census whose
   listed PID disappears or whose identity does not stabilize is discarded and retried from a
   fresh `/proc` PID list: at most 20 attempts, 0.25 seconds apart, so a burst of processes
   exiting after the writer stop delays the proof instead of refusing the deploy. An incomplete
   census never becomes an empty snapshot; persistent permission or malformed identity failures,
   live or unclassified writers, and controller changes still refuse without proof. The proof
   still requires two complete, stable snapshots with the real controller identity.
3. `principal-cutover` performs the floor and role stages in one runtime process. It requires
   the lease in `proved` phase for this channel and nonce, consumes the quiescence proof plus
   the drained legacy-owner inventory, enumerates `docker-compose.yaml` (failing closed on any
   unclassified service), and adds the producers MVR-01B does not classify — the Companion
   proxy, credential rotation, the headless CLI, and bootstrap/init. Only then does it record
   the floor, re-prove the same lease and registry revision, and bootstrap the role.
4. `deployment-finish` closes the window.

`require_complete_fence` refuses step 3 if the inventory is incomplete, if writers were not
drained, if the inventory was not revalidated after quiescence, if it was probed once, if any
producer role is missing, or if operations are not fenced. `principal-cutover` also refuses
without the proved deployment lease for this channel and nonce, and it preflights the auth
posture before the floor write. The fact that this invocation advanced the floor is held only
in process, never accepted from a caller flag. If bootstrap fails before a role record becomes
durable, the failed-bootstrap role recheck and removal of that attempt's MVR-03 floor and fence
run under the same principal-store lock used by the bootstrap floor guard and first-role write,
before the wrapper releases the stopped window. A pre-existing floor is never eligible
for compensation. If a complete matching role became durable before a later bootstrap step
failed, it is never rolled back or reported as success. That case, an unreadable registry,
changed lease, any other ambiguous role state, or failed compensation returns the distinct
fail-closed status `75`; the wrapper preserves the lease/restart fence for repair instead of
restarting old producers. No numeric child status authorizes release: Compose can return the same
status as the runtime without executing it. A clean failure instead writes a private, HMAC-signed,
one-shot receipt bound to the wrapper's random attempt id, current channel/deployment nonce, and
floor/result registry revisions. A second one-shot verifies that binding against the still-proved
lease and current no-floor/no-role state, then consumes the receipt; only that success lets the
wrapper release. A missing, forged, stale, unsafe, or replayed receipt — and every signal or
container death — preserves the lease/restart fence. A crash before the floor leaves old auth state
authoritative and the migration untouched.

**Automated, explicit activation (#4524).** `scripts/lib/instance_state_deployment.sh` invokes
step 3 between `deployment-prove` and `deployment-finish` only when
`MVR03_PRINCIPAL_CUTOVER=1`. Deploying a capable image without that opt-in never advances the
floor. The `instance-state-init` one-shot consumes the same generated runtime-env credential
layer and `COMPANION_UI_PROXY_HOSTS` declaration as `api`; it does not receive the API's
unrelated Heimdal/GitHub host-secret layer. The exact three native launcher producers are
mounted read-only under `/run/principal-fence-native-producers`, and a missing declared path
fails before the floor is written.

**Rollback: credential-only images are blocked.** While the floor exists,
`_preflight_scalar_rollback` raises `CapabilityNotReadyError` before materializing any legacy
projection. A pre-MVR-03 image has no producer for the role record and would resolve requests
with no principal at all, so scalar rollback is refused rather than degraded. The MVR-01
rollback launcher and native preflight inherit this refusal through the same code path.

**Compatible images.** Rollback must target an image that understands
`agentic-pkm.local-operator-principal.v1`. Compatible roll-forward exports the prior image's
final credential/auth revision under the store lock
(`LocalOperatorPrincipalStore.export_final_auth_state`), verifies its recorded fork, and
reconciles only an *unambiguous* credential rotation into the same role id. Missing,
divergent, or ambiguous auth state fails closed without overwriting either lineage. The floor
may be lowered only by a later explicitly verified reversible migration — never by a scalar
rollback.

**Cutover operation.** Run one ordinary governed channel deploy/start with the explicit
one-time opt-in; the wrapper owns the stopped-window operation and its compensation ordering:

```bash
MVR03_PRINCIPAL_CUTOVER=1 scripts/deploy_channel.sh deploy <dev|test|prod> <sha>
```

The posture is **read** from server configuration (`API_KEY`, `COMPANION_UI_PROXY_HOSTS`), so
the subjects bound at bootstrap are the ones the request path will actually admit.
`config/deploy/{dev,test,prod}.env` explicitly sets
`MVR03_PRINCIPAL_LOOPBACK_LISTENER=0`: Docker-published traffic is not proven loopback inside
the API container. A future/native channel may declare `1` only when its effective listener is
proved loopback-local. Both `scripts/deploy_channel.sh` and `scripts/start_full_system.sh` pin
that declaration from the selected channel file rather than trusting ambient shell state. The
wrapper passes the resulting `--loopback-listener` declaration to the atomic cutover. A bare
`scripts/start_full_system.sh` invocation uses its existing implicit `dev` channel for this
declaration too, rather than accepting an undeclared ambient value. Every
request still proves loopback independently in
`app/auth.py::resolve_auth_subject` before that subject is used. `API_KEY` remains config input,
never argv, command output, or a receipt.

**Governed commands (run against a live instance, outside the cutover window).**

```bash
REG=/app/instance-state/agentic-pkm/vault-registry.md

# Confirm the role resolves before enabling request selection.
python -m app.instance.runtime principal-show --registry-path "$REG" --consumer cli

# Governed credential rotation; preserves the role id and keeps the loopback/proxy subjects.
# The new key arrives on stdin, never in argv (/proc/<pid>/cmdline and shell history are
# both readable, so a --credential flag would leak the key it exists to protect).
printf '%s' "$NEW_KEY" | python -m app.instance.runtime principal-rotate-credential \
  --registry-path "$REG" --credential-stdin

# Governed role addition; the new role receives a DISTINCT principal id.
python -m app.instance.runtime principal-add-role \
  --registry-path "$REG" --kind human --label "owner"

# Governed posture change; the only way to drop a bound subject. Refuses to drop the last one.
python -m app.instance.runtime principal-revoke-subject \
  --registry-path "$REG" --subject trusted_companion_proxy

# ADR-0070 remote MCP: bind the remote subject before the remote ingress can act for the role.
# Revoking it (principal-revoke-subject --subject remote_mcp_grant) refuses the next remote
# request; revoking the host grant remains the authoritative kill.
python -m app.instance.runtime principal-add-subject \
  --registry-path "$REG" --subject remote_mcp_grant

# Roll-forward lineage. The export carries the PRIOR IMAGE's configured credential (read from
# its environment inside the stopped window), not the role record's own fingerprint. The
# reconcile consumes the export on success, so it can never be replayed over a later rotation.
printf '%s' "$OLD_IMAGE_KEY" | python -m app.instance.runtime principal-export-auth-state \
  --registry-path "$REG" --credential-stdin
python -m app.instance.runtime principal-roll-forward --registry-path "$REG"
```

Every receipt is redaction-safe: opaque role id, bound subjects, revision, provenance, and a
`credential_bound` boolean. No credential, fingerprint, or filesystem path is printed.

`--loopback-listener` declares that this deployment exposes a loopback-local listener, which
makes `trusted_loopback` a *bindable* subject. It is not a substitute for enforcement: every
request independently proves loopback in `app/auth.py::resolve_auth_subject` before that
subject is used.

## Live post-deploy UI smoke

A deploy is verified by an **end-to-end UI smoke against the live gateway**, not only by container health. This closes the gap noted in memory `project_companion_gateway_topology` (failures observed were transient `[Errno 61]` connection refusals and stale code after a pull-without-restart, with no live post-deploy UI check to catch them).

Contract (part of S4/S5 verification):
- **Fail-loud companion UI preflight before mutation.** Before a non-dry-run deploy writes the channel pin, applies a migration through Compose, or recreates a container, launch and close Playwright Chromium once, and prove the post-deploy pytest smoke command can start via an offline `pytest --collect-only` on the live-smoke module. A missing Python package, browser runtime, or pytest — or a live-smoke module that fails to import or collects nothing without its intentional `COMPANION_UI_SMOKE_URL` self-skip — blocks the deploy before channel mutation; the deploy script does not install host dependencies implicitly.
- **Per-gateway Playwright smoke.** After the health gate, run a headless Playwright check against each deployed gateway's URL (`http://<host>:8111|8112|8113/`) that loads the workspace shell, asserts the page renders (not a blank/error page), and verifies the authoritative `environment` field in the gateway-proxied operator-health payload matches the expected release channel. The rendered page must also expose gateway-owned `pkm-runtime-channel` and `pkm-runtime-git-sha` metadata; the latter comes from the image-baked `VCS_REF` and must match the exact deployed SHA, so a stale gateway cannot pass by proxying a fresh API. Channel and build proof are independent of active-vault state: the `workspace-vault-channel` DOM row is vault telemetry and may be absent in the valid picker/no-active-vault posture. The repo already has browser-runtime Playwright harnesses for the companion UI (`tests/companion_ui/browser_runtime_harness.py`, `tests/companion_ui/test_companion_ui_live_smoke.py`) to build on.
- **Embedding-cutover transition is explicit and narrow.** A governed dimension-changing cutover such as `docs/runbooks/RUNBOOK_BGE_M3_CUTOVER.md` necessarily restarts the new profile before its full rebuild can make `embedding_index` green. `--ack-embedding-rebuild-required` may therefore admit only the transitional health payload where `embedding_index` is the sole failed required check and its status is exactly `rebuild_required`, and only when `/readyz` returns HTTP 503 while the Product readiness snapshot remains usable. A green `/readyz` always requires `/api/health.required_ok=true`, including acknowledged deploys; ordinary deploys and rollbacks remain strict. To make the red transition reachable without weakening the container health contract, the deploy executor stages API/worker/watcher/capture startup, waits for API `/healthz`, and then starts the gateway without re-applying its `api: service_healthy` startup dependency; the API container itself remains unhealthy on strict `/readyz` until the rebuild succeeds. Without the acknowledgement, the normal combined Compose startup remains strict. Every other required-health failure remains blocking. The acknowledgement is recorded in the deploy receipt and is not a TEST PASS, PROD verification, emergency bypass, or permission to reindex; strict `/readyz`, index doctor, and cited retrieval verification still run after the full rebuild before promotion acceptance.
- **Catch the known failure modes.** The smoke must fail loud on (a) gateway unreachable / connection refused, and (b) a served page whose `/version`-equivalent runtime marker does not match the SHA just deployed (stale-code detection).
- **Run it as part of the deploy, not after.** The smoke is a deploy gate, the same way `/healthz` is — a green container with a broken or stale UI is a failed deploy.

## Auth↔topology decision

**Decision: the local reverse-proxy / docker-bridge hop may be treated as a trusted proxy via configured `X-Forwarded-For`; untrusted callers stay rejected.** Host networking is the accepted alternative where a proxy is not in front. This reconciles loopback-trust with the docker bridge without weakening the #2223 intent that state-changing companion API routes reject untrusted non-loopback callers.

Why it is needed: the API trusts loopback callers (`require_loopback_or_api_key` in `app/auth.py`), but when the gateway/browser reaches the API across the docker bridge, the immediate peer is the bridge address, not loopback. Without an explicit trusted-proxy path, legitimate same-host UI traffic to vault browse/select/initialize is rejected unless `API_KEY` is configured.

How it is implemented: `_effective_client_host()` in `app/auth.py` reads the first `X-Forwarded-For` hop **only when the immediate peer is trusted**: loopback by default, or an operator-declared local docker bridge/reverse-proxy peer via `COMPANION_TRUSTED_PROXY_HOSTS`. A direct external caller cannot spoof loopback by setting the header because non-trusted immediate peers are judged by their own address. Issue **#2706** hardens and documents this posture explicitly:
- The trusted-proxy boundary must be a loopback-local proxy, an explicitly configured local docker bridge/reverse-proxy peer, or host networking so the `X-Forwarded-For` trust assumption holds.
- Untrusted non-loopback callers without a valid API key remain rejected (`require_loopback_or_api_key` still 401s — preserves #2223).
- The deployment topology (managed gateway + API on the same host) must keep the proxy allowlist narrow; if a channel is ever bound to a LAN/Tailscale interface for UAT, the API-key path (not blanket loopback trust) governs untrusted callers.
- S6 verification is locked by `tests/api/test_auth_proxy_topology.py` and `tests/api/test_companion_auth_loopback_behind_proxy.py`: a loopback-local or configured same-host proxy may assert the client via `X-Forwarded-For`, while a genuinely non-loopback caller or unconfigured bridge peer with forged `X-Forwarded-For` remains rejected.

The production devUI read path does **not** reuse that forwarding mechanism. #4841 first rejects
every forwarded identity header, including `Via`, then preserves direct loopback + local Host or
accepts only `resolve_auth_subject(request, None) == SUBJECT_TRUSTED_COMPANION_PROXY` for the
configured Companion container peer. The gateway exposes only exact GET `/api/devui/overview`
and strict GET `/api/devui/focus?subject=...`, constructs a fresh no-credential/no-forwarding
request, and preserves upstream status/JSON. No API key, arbitrary bridge peer, wildcard, write, or
inside-container peer-loopback inference enters that exception.

## What this supersedes

- **`docs/ENVIRONMENTS.md` §Deployment.** That document remains the SoT for environment *selection* and *path scoping*; its deployment subsection now points here for *how a deploy happens*. The current-reality matrix and the ad-hoc startup wrappers described there are superseded by the build-once/promote + managed-units model in this document.
- **The narrow scope of #2527.** Its dirty/diverged checkout finding remains the reproducibility constraint. #6228 adopts protected stable source authority through `docs/RELEASE_CHANNELS/README.md`, superseding ADR-0040 §1–§2. After actual pinned-image cutover, this document supplies the physical mechanism for the approved C/D, rather than an editable checkout. It does not independently select promotion authority or establish running-prod state.
- **The `nohup` gateway launch** in `scripts/lib/companion_ui_startup.sh` is superseded by §Gateways as managed units.

This document does **not** supersede `docs/RELEASE_CHANNELS/README.md` (channel identity, per-channel DB, promotion-plan/rollback/migration-classification contracts) — it implements the physical deploy beneath those contracts and references them rather than restating them.

## Historical implementation slices

The epic (#2655) was delivered as the slices below. S1 is this document. The original task descriptions are retained for provenance; they no longer represent open work. The terminal S7 cutover was operator-gated because it authorized full-environment downtime and could apply forward-only migrations.

- **S1 — Canonical deployment spec (this slice).** `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md` + `docs/ENVIRONMENTS.md §Deployment` pointer. Docs-only. *Done in this PR.*
- **S2 — CI builds SHA-tagged image.** CI workflow builds the app image from the repo `Dockerfile`, injects `VCS_REF`/`BUILT_AT`, tags it `ghcr.io/<owner>/pkm-app:<sha>`. Target: `.github/workflows/**` (new build job), reuse the existing `Dockerfile` and the `Makefile` `VCS_REF`/`BUILT_AT` computation.
- **S3 — Artifact identity enforcement + per-channel pin.** Push the SHA-tagged image to GHCR; introduce a per-channel deploy-pin (`config/deploy/<env>.env` with `APP_IMAGE_TAG`); make the base compose `image:` reference the pinned tag with the repo `/app` bind-mount removable behind a flag. Before deploy receipts claim byte identity, enforce either digest pinning or explicit SHA-tag immutability in the registry path. Target: `.github/workflows/**`, `docker-compose.yaml`, new `config/deploy/*.env`.
- **S4 — Gateways as managed units.** Replace the `nohup` launch with a declared per-channel unit (containerized or `launchd`) with restart-on-failure and recreate-on-deploy; add the per-gateway live Playwright post-deploy smoke. Target: `scripts/lib/companion_ui_startup.sh`, `scripts/{dev,test,prod}/start_*_ui.sh`, new unit definitions, `tests/companion_ui/` Playwright smoke.
- **S5 — Deploy script + retire app bind-mount.** A deploy script implementing §Deploy procedure (pin → migration gate → recreate api+gateway → liveness/readiness gate → record SHA) and §Rollback; remove the `./:/app` app-code bind-mount so channels run the pinned image and `/version` becomes authoritative for the running code. Target: new `scripts/deploy_channel.sh` (or equivalent), `docker-compose.yaml`, `Makefile` deploy targets.
- **S6 — Verify/formalize auth↔topology.** Verify and lock the configured trusted-proxy (`X-Forwarded-For` only when peer is loopback or explicitly allowed) topology; add/confirm tests that exercise the proxied path and assert untrusted non-loopback callers and unconfigured bridge peers are still rejected (#2223, #2706). Target: `app/auth.py` (formalize/comment), `tests/**` covering `require_loopback_or_api_key` + `_effective_client_host` on the runtime path.
- **S7 — Cutover (OPERATOR-GATED, `agent:needs-human`).** Cut all three channels over from the shared-checkout bind-mount to pinned images, recreate API + managed gateways, run the migration gate (forward-only ack) and the health + UI smoke gates. **Authorizes full-environment downtime and may apply forward-only migrations — requires operator acknowledgement before execution.** Target: the live host; run S5's deploy script per channel under operator supervision; record receipts in `ops/promotions/`.

Delivery status (2026-10-10): S1–S6 were delivered (#2668, #2693–#2697); the pinned-image reconcile, readiness preflight, and fleet-model guard were delivered in PRs #3206, #3205, and #3207. Issue #2698 is closed; its final public receipt records the production deployment at SHA `311631b08efdf08809a5677d20e3612f80a0022c`. That receipt does not establish fresh equivalent `dev` and `test` evidence here. See the [historical cutover receipt index](PINNED_IMAGE_CUTOVER/README.md). Post-merge `dev` → `test` repository support is implemented under #5922; live activation and pilot acceptance remain on #5675, as recorded in [FAST_PR_TO_DEV_TEST_AUTOMATION](../plans/FAST_PR_TO_DEV_TEST_AUTOMATION.md).

## Suggested validation

- Markdown/doc lint or link check if the repo provides one; otherwise manual review against epic #2655 and the verified current-reality matrix above.
- Confirm the matrix values still match `docker-compose.{dev,test,prod}.yml`, the gateway port constants in `serve_dev_page.py`/`serve_production_page.py`, and the launch path in `scripts/lib/companion_ui_startup.sh` when those surfaces change.

## Source anchors

- Epic #2655; adopted #2527; S6 bug #2654 (fixed by PR #2665); version marker #2602; auth intent #2223; full-host vault mounts #2310; legacy `/app/vault` re-baseline #2386.
- `docs/ENVIRONMENTS.md` (environment selection + path scoping), `docs/RELEASE_CHANNELS/README.md` (channel identity / promotion / rollback / migration classification).
- LearningSignal `lrn_20260629093241_59713bc1` (no-deploy-SoT root this epic repairs).
