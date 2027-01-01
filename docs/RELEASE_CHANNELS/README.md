---
name: Release Channels Specification
description: Capability specification for running a stable prod build against the real vault while dev continues evolving on the same single-user machine
type: specification
authority: SoT for the release-channels capability; names channel identity, isolation invariants, promotion contract, and rollback posture. Does not override runtime truth in docs/ARCHITECTURE.md or current environment selection semantics in docs/ENVIRONMENTS.md.
source_of_truth: docs/ROADMAP.md (v6.0 line), docs/ENVIRONMENTS.md (env model it extends)
related_docs:
  - docs/ENVIRONMENTS.md
  - docs/ARCHITECTURE.md
  - docs/OPERATIONS.md
  - docs/DB_SCHEMA.md
  - docs/LOCAL_TEST_BOOTSTRAP/README.md
  - docs/plans/V60_CAPABILITY_AND_AGENT_EVOLUTION.md
---

State: Active specification for the release-channels capability. Promotion skills now exist under `.codex/skills/`; this doc remains the canonical boundary and invariant contract they consume.
Doc role: Core SoT for the release-channels capability
Owner: `docs/ROADMAP.md`
Temporal class: strategic
Review cadence: biweekly
Last reviewed: 2026-10-23 (#6228 gated stable source-policy adoption; running-prod observations remain separately scoped)
Current infrastructure observation reference: 2026-10-21, `yggdrasil-infra/CURRENT_STATUS.md`; dated acceptance receipts remain separately scoped.
Last verified against: docs/ENVIRONMENTS.md, docs/ARCHITECTURE.md, docs/STATUS.md, docs/OPERATIONS.md, docs/DB_SCHEMA.md, docs/DEV_TEST_PROD_STARTUP_REDESIGN/README.md, docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md, config/platform/product_tars_channel_topology.v1.schema.json, app/ops/product_tars_channel_topology.py, app/release_channels/promotion_receipt.py, docs/adr/ADR-0040-prod-promotion-ref-main-interim.md; live read-only checks and MARR acceptance state in [Issue #5618, 2026-10-03 addendum](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5618#issuecomment-5973820903)

# Release Channels Specification

## Current live posture

Current physical host, VM-role, engine, network, storage and service observations belong to
[yggdrasil-infra — Current local infrastructure](https://github.com/RasmusTho/yggdrasil-infra/blob/main/CURRENT_STATUS.md),
with a dated 2026-10-21 snapshot and explicit gaps. Builder Vault carries the operational handoff
and private evidence locator. This specification retains release-channel identity, isolation,
promotion and rollback requirements; the status view is descriptive and grants no operation.

The October 3 dev/test observations formerly repeated here are historical, including the unknown
TEST build and absent-worker claims. Earlier single-call Model Access and staged deployment receipts
retain their exact candidate and scope; they do not establish current health or promotion eligibility.
The single-host Compose model below remains a fallback/reference model rather than current fleet
inventory.

The promotion chain remains `dev → test → prod`, but it cannot start until the candidate identity is
immutable and observable, the new-host deployment handoff is authoritative, `test` is reachable, and
test verification produces a durable PASS receipt. A liveness response alone is not a promotion gate.

Channel placement is separate from channel identity and promotion. Each `dev`, `test`, and `prod`
channel is intended to run on its qualified TARS-hosted Linux VM; exact VM/engine, source/image,
ingress/auth, health/version, data, backup, and rollback identities come from the redaction-safe
`product_tars_channel_topology.v1` input. Demerzel/Mac mini is control/development/client/operator
infrastructure, local Compose/Colima is a non-authoritative development fallback, and TARS VM
`bob-1` (VM ID `102`, formerly `vm102`) is the separate Builder System / Dev System target, running
guest/system `builder-system`. This specification does not
claim any of those live qualification or deployment facts.

Provider/model choice remains capability- and configuration-resolved; release-channel placement
does not encode a named provider, model, or Codex-only architecture.

This directory specifies the capability that lets a **stable build run in prod against the real vault** while **new feature work continues in dev across the same governed runtime fleet**, without dev churn destabilizing prod and without prod freeze blocking dev.

This is the capability that turns the existing `dev` / `test` / `prod` environment model into something the operator can actually *use* day-to-day. [ENVIRONMENTS.md](../ENVIRONMENTS.md) today defines environment selection and artifact path scoping, but it explicitly leaves deployment automation, schema separation between long-lived environments, and cross-channel safety out of scope. That gap is what blocks running a stable operator-facing system while active development continues — and therefore what this capability closes.

## Current direction: safe prod and gated promotion

Safe production binding and explicit promotion authority are both required. Issue #6228 adopts the
gated `stable` source policy from ADR-0068 D4 and supersedes ADR-0040 §1–§2. Repository adoption
does not move a live ref, perform a physical cutover, or establish what prod currently runs.

Before promotion workflows can be trusted, the prod runtime must be running safely: correct compose overlay (`docker-compose.prod.yml`), explicit project namespace (`pkm-prod`), explicit `PKM_ENVIRONMENT=prod`, and the operator-configured `.env.prod.local` default pointing at the Midgård prod vault. This binding is not optional, but it is configured once per machine rather than restated on every startup.

### Prod runtime binding

A correctly bound prod startup requires all four elements to be explicit and operator-verified before the process starts:
1. Compose file: `docker-compose.yaml:docker-compose.prod.yml`
2. Project namespace: `pkm-prod` (prevents resource collision with dev/test)
3. Environment selector: `PKM_ENVIRONMENT=prod` (controls vault root, DB name, artifact paths)
4. Vault root: `.env.prod.local` resolves to the real Midgård vault (never a dev or test path)

Use `make prod-start-full` for the canonical prod startup that enforces all four. See `docs/runbooks/RUNBOOK_STARTUP_FULL_SYSTEM.md §Startup command semantics`.

### Repository promotion support and live acceptance

The staged skills and actual production entrypoints require TEST-qualified source C, its
qualified immutable image D, trusted green TEST evidence, a durable signed functional PASS, and
explicit human approval of the concrete promotion plan. Existing migration classification and
forward-only acknowledgement gates remain binding.

`.github/workflows/harness-selfverify.yml` runs its harness and writes no promotion-test receipt.
STARTUP-04 supplies the signed receipt writer and admission validator; an authorized runner must
provide actual isolated functional observations for C/D. Fixtures, CI green, native PG/smoke and a
Markdown PASS do not establish that live receipt. See `promote-to-test` for its producer contract.
Physical model qualification, production effects and feature acceptance remain separate gates.

The runner is `scripts/promotion_test/run_on_host.sh` (#6856). It runs on the TEST VM as root, inside an
isolated Docker instance, because the instance-state launcher refuses to prepare state while TEST's own
writers run on the same host. The steps:

1. It migrates an empty database with the image PROD runs, which gives PROD's schema.
2. The candidate image migrates that database to the candidate's head.
3. It starts the candidate api and companion UI.
4. It records readiness, version and schema, and applies the smoke and UI checks.
5. It removes the instance, its storage and its image.

`python -m app.release_channels.promotion_test_inputs prepare` then turns `observations.json` into the
writer's render, manifest, admission context and check report.

The isolated stack has no model access, no embedding index service, no worker or watcher and no vault
content. By owner decision (2026-12-18), smoke and UI pass when only those named dependencies fail
(`HEALTH_EXCEPTIONS` in that module); any other required failure fails them. The PROD deploy health
gate still requires full health with real model access after the update.

## Human need this serves

One specific cognitive-support outcome from `docs/CONCEPTS/USER_NEEDS_MODEL.md`:

- **The system must be trustworthy enough to live in.** If every dev session risks the real vault, the operator cannot adopt the system as a daily surface. Without a stable channel, "using the system" and "developing the system" are the same activity, and that activity is too risky for real cognitive work.

Secondary needs served:

- **Operator can recover from a bad release** — rollback is a first-class operation, not an improvised git dance.
- **Developer can move fast without fear** — dev-side schema and runtime experiments cannot reach the prod DB or prod vault.

## Capability boundary

The release-channels capability owns:

- **Channel identity** — what "stable" and "dev" refer to in terms of code ref, DB, vault, and runtime artifacts.
- **Channel isolation invariants** — what must not leak between channels at any time.
- **Promotion contract** — how a commit on `main` becomes the running `stable` build, including migration posture.
- **Rollback posture** — how the operator returns prod to a previous known-good state.
- **Concurrency rule** — how prod and dev processes coexist on the same single-user machine without interfering with each other.

It does **not** own:

- environment selection semantics (owned by [ENVIRONMENTS.md](../ENVIRONMENTS.md));
- local verification bootstrap (owned by [LOCAL_TEST_BOOTSTRAP](../LOCAL_TEST_BOOTSTRAP/));
- health/status contracts (owned by [HEALTH.md](../HEALTH.md));
- CI pipelines or hosted deployment automation (remains out of scope in this single-user wave);
- multi-vault hot/cold decomposition in prod (future work; flagged below).

Channel isolation also does not imply a vault-global writer lock. The shipped YouTube candidate
path performs source fetch, real-time transcription, extraction, and rendering without publication
ownership; unrelated governed writes and different candidate targets can proceed concurrently.
Only the final local macOS/Linux create-once step is target-scoped: WriteGuard, invocation-owned
parent preparation, hidden complete-file stage, atomic no-replace, and a parent durability fence.
Same-target overlap is first-write-wins with no ordering or fairness guarantee. This mechanism adds
no process coordinator, global `Sources/` invariant, migration, or network/distributed semantics.

## Channel model

Three channels map one-to-one onto the existing environment model, but add identity and isolation guarantees.

DB isolation is two-layer: a **container layer** (shipped, PR #596) provides physical isolation via separate Postgres containers on dedicated host ports; a **resolver layer** (Issue #594, closed 2026-04-24, shipped) ensures application code resolves the correct DB name through `app.config.environment` rather than hard-coded strings. Both layers are shipped.

| Channel | Environment | Compose target | Postgres port | Code ref | Vault | Runtime artifacts |
| --- | --- | --- | --- | --- | --- | --- |
| **stable** | `prod` | `make prod-up` | 15432 | protected `stable` authority; approved TEST source C/image D (see [Promotion model](#promotion-model)) | real operator vault | `tmp/` |
| **dev** | `dev` | `make dev-up` | 15433 | `main` or feature branch | `vault-dev/` | `tmp-dev/` |
| **test** | `test` (workflow-driven) | `make test-up` | 15434 | current worktree | `vault-test/` | `tmp-test/` |

The channel is the operational identity; the environment is the runtime selector that resolves paths and policies. A channel's build can be inspected by resolving its code ref; its data footprint can be inspected by resolving its DB name (via Issue #594), vault root, and runtime-artifact directory.

### Multi-vault registry rollout state

Each channel now has a protected named `instance-state` volume mounted at `/app/instance-state` in
API, worker, watcher, and Heimdal capture watcher; prod's `pkm-prod_instance-state` volume is
external and the canonical prod startup/deploy wrappers provision it idempotently. All four
consumers fail-exit through one resolved-path/permissions preflight before starting and use
`/app/instance-state/agentic-pkm/vault-registry.md`. A separate private host bind at
`/app/instance-ownership` carries the HMAC-keyed canonical-root ledger shared across dev/test/prod,
preventing equal or overlapping content roots from becoming active in different channels. Canonical
wrappers resolve its source to one absolute, checkout-independent host-state path before Compose
interpolation; checkout-relative fallbacks are forbidden, and every consumer rejects an active
host-global deployment lease regardless of which channel owns it.

MVR-01B also wires the canonical deploy and start wrappers to one host-global-leased and
channel-fenced producer. Before any init or mutation, it derives dev/test/prod/native legacy owners
from canonical channel/runtime env files, stopped or running Compose writer config and scalar
stores, the native scalar store, and the governed caller binding; two identical snapshots are
required to create the private baseline. Before recreate it then installs the host lease and restart
fence, stops API, worker, watcher, and Heimdal, probes dev/test/prod/native consumers twice, and
durably proves quiescence. The owner producer must reproduce its baseline twice after that stop
before marking it drained. A missing or racing source, or an equal/nested root across owner domains,
fails closed before partial ledger seeding; a post-stop failure leaves the fence in place. While
stopped the finalizer captures the final legacy scalar payload, imports or preserves it on the
durable volume, verifies the private production-derived owner inventory, seeds the shared ledger,
optionally restores a verified backup, and creates the next registry/ledger/key backup. The fence is
removed only after that sequence succeeds; consumer preflight rejects a missing mount, missing
established state, incomplete owner bootstrap, or surviving fence without creating replacement
state. An explicitly selected rollback image that predates the runtime preflight module may pass
only the Compose-owned compatibility guard and only when the host-global lease and every channel
restart fence are absent; module absence during normal startup or deploy remains a fail-closed
error.

MVR-01C authorizes registry cutover only through one complete guarded authority revision. Until
that revision atomically installs the explicit scalar target, authenticated mutation-filtering
gateway, deny-by-default native guard, current legacy projection, minimum-runtime floor, and
roll-forward lineage, the registry remains `authority: dormant` and every registration producer
stays sealed. A complete revision makes the registry authoritative and unseals second-registration
producers in the same commit; the legacy scalar app-local file then becomes an authenticated
compatibility projection rather than independent authority. Transfer, relocation, and removal
producers remain sealed for their later owner-defined activations.

A supported previous scalar image may start only for the validated binding, with no direct host
port or non-selected content mount, through the authenticated gateway; native rollback fails
closed until it has an equivalent mutation-filtering boundary. Roll-forward runs inside the normal
host-leased, restart-fenced stopped-writer deployment window and must merge the authenticated
scalar session as the next registry revision before finalization permits recreate. Missing,
partial, divergent, stale, or interrupted state remains fenced and retryable instead of silently
falling back to either authority source. The detailed deployment mechanics are owned by
[Deployment and Environments](../deployment/DEPLOYMENT_AND_ENVIRONMENTS.md).

**MVR-06 minimum-runtime floor (MVR-06A, #3863, shipped; opt-in).** A channel advances to
`minimumRuntimeSchema=mvr-06` only when its deploy runs with `MVR06_BACKGROUND_CUTOVER=1`; merely
deploying a capable image never does. The floor commits in one registry generation that also
qualifies the registry schema to `agentic-pkm.instance-vault-registry.v3`, before the first
background-role, delegation, intent, or compatibility field. Compatibility posture:

- **Compatible images:** an image containing `app/instance/background_authority.py` (MVR-06A or
  later) understands the v3 schema, the delegated background-role record, and the staged intent;
  it is the only valid rollback or roll-forward target for a floored channel.
- **Older images are refused:** every pre-MVR-06 image (MVR-05D `92e6740a4` and earlier) accepts
  only registry schemas v1/v2 and stops at its existing consumer-preflight schema gate before
  registry, principal, or vault access. Scalar rollback is already refused by the MVR-05 floor. A
  rollback to such an image therefore leaves the channel down rather than half-started; recovery
  is a roll-forward to a compatible image, never a projection that discards background intent.
- **Floor lowering:** no producer lowers it. Only the cutover's own compensation removes an MVR-06
  floor, and only when that same attempt committed no intent. An operator `deployment-finish
  --restore-root` of a pre-floor backup returns the channel to MVR-05 state and may leave an inert
  `background-runtime-role.json` (ignored before the floor and reused or refused by the next
  cutover); that restore is an explicit operator recovery, not a rollback path.

**MVR-06D many-binding dispatch floor (MVR-06D, #3866, shipped; operator-run).** A channel
advances to `minimumRuntimeSchema=mvr-06d` only through `background-many-binding-activate`
inside a proved stopped window; deploying a capable image never does. The same generation
qualifies the registry schema to `agentic-pkm.instance-vault-registry.v4`, before the first
recoverable-claim or reconciliation write and before any many-binding enrollment or start.

- **Compatible images:** an image containing `app/services/outbox_claims.py` (MVR-06D or later)
  understands claim fencing tokens, `effect_pending`, `effect_reconciliation_required`, and
  binding/global claim dispatch; it is the only valid rollback or roll-forward target for a
  channel at this floor.
- **Older images are refused:** every MVR-06A–06C image (MVR-06C `6da6e2342` and earlier) accepts
  only registry schemas v1–v3 and stops at its consumer-preflight schema gate, so it never
  reinterprets claim or reconciliation state with 06A–06C semantics.
- **Floor lowering:** none. No compensation exists for this floor and the claim migration is
  forward-only; no lossless downgrade contract is defined.

## Invariants (MUST hold)

These extend the cross-environment invariants in [ENVIRONMENTS.md §Cross-Environment Invariants](../ENVIRONMENTS.md) with channel-scoped isolation rules.

1. **DB-per-channel.** Each channel runs against a separate logical Postgres database in a single local cluster. The outbox, event log, and any schema-carrying table lives in the channel's own DB. No cross-channel writes. No cross-channel consumers.
2. **Vault-per-channel.** No channel ever writes to another channel's vault root. The prod vault is never targeted by dev or test processes, including during migration, reset, or experimentation.
3. **Runtime-artifacts-per-channel.** Watcher state, heartbeats, incident logs, event logs, and all other runtime artifacts stay under the channel's runtime-artifact directory. Already partially true via [ENVIRONMENTS.md §Stores and Persistence](../ENVIRONMENTS.md); this capability extends the same rule to the DB.
4. **Code-ref-per-channel.** Protected `stable` authorizes the exact TEST-qualified source C and immutable image D recorded in the approved plan. A generated stable merge M is authority evidence, not a tested source version or image. Normal forward execution deploys C/D, with `/version` and the receipt matching C and the running image matching D. A legacy checkout remains reproducible from a clean, committed tree (Issue #2527); `prod_ref_fitness.py` checks that property against `stable` but does not grant promotion authority. A checkout that would execute unqualified M is refused before the stable PR. Dev work cannot swap code under a running prod process: existing checkouts stay separate, and pinned-image channels have no live repo bind-mount. The [deployment owner](../deployment/DEPLOYMENT_AND_ENVIRONMENTS.md) owns physical identity and receipt checks.
5. **Promotion is explicit and recorded.** No implicit promotion. Every stable-ref movement is an intentional operator act with a resolvable receipt (git tag annotation, log entry, or equivalent).
6. **Rollback is always available.** The previous stable ref is always resolvable and the migration reversal path is always specified at promotion time. If a migration is not reversibly specified, the promotion is rejected.
7. **Same contracts everywhere.** Channel separation does not change the event envelope, artifact identity, provenance, receipt semantics, or write-safety rules. A channel is an operational boundary, not a different product.

### Compose/env binding invariant (Issues #1627, #1655, #1769)

A channel's compose overlay must bind `PKM_ENVIRONMENT`, `DATABASE_URL`, and `DB_DSN` to values that match the **intended channel** — not another channel. A test stack whose compose declares `PKM_ENVIRONMENT=prod` would direct all writes at prod resources despite running under the test project namespace; this is a channel-isolation breach.

**Omitted bindings are violations (Issue #1655).** The base compose file feeds every app service (`api`, `worker`, `watcher`) from an `env_file` chain whose first layer is `config/runtime.defaults.env` (prod `app` DSNs). If a channel's overlay omits `DATABASE_URL` / `DB_DSN` for a channel-critical service — by dropping the keys or the entire service block — compose layering silently resolves the binding from that chain. The preflight therefore checks the **effective** binding and fail-closes when it lands on another channel or cannot be verified.

**Resolution follows the full env_file chain (Issue #1769).** Compose services may declare multiple `env_file` entries and **later files win**: the base services layer `${WATCHER_RUNTIME_ENV_FILE:-./tmp/runtime.env}` (written by `scripts/export_runtime_env.sh`, carrying `DATABASE_URL` / `DB_DSN`) *after* the defaults file, so the defaults alone are not the effective binding. For omitted DSN keys, the preflight resolves the per-service `env_file` chain of the merged compose model (base `docker-compose.yaml` + overlay, overlay entries appended) in declaration order, interpolating `${VAR:-default}` path expressions the way compose does (invoking environment first, then `.env` in the compose directory). It fail-closes when:

- the effective DSN resolves to another channel (e.g. a prod overlay whose omitted DSN is won by a `tmp/runtime.env` layer carrying `app_test`), or
- a layer that would win exists but cannot be read, or
- a **required** layer is missing at preflight time (compose would refuse to start; the preflight does not silently assume absence), or
- a layer's path expression cannot be resolved, making the effective binding unverifiable, or
- the winning entry for a channel-critical key is a bare `KEY` line (no `=`): compose treats it as unset/host-environment passthrough at `compose up` time, so the effective binding is unverifiable at preflight time (a later layer that redefines the key still supersedes it).

A `required: false` layer that is absent at preflight time contributes nothing, exactly as compose treats it; the preflight verifies the layering **as it stands at preflight time** — creating or editing env-file layers after the preflight and before stack start bypasses the guard. When no base compose file sits next to the overlay, the base layering is modeled as the single committed defaults file, preserving the #1655 contract.

Omission is only acceptable when the chain-resolved value already binds the intended channel. The prod overlay is explicit about prod/app DSNs because local dev startup also writes `tmp/runtime.env`; prod must not depend on that default optional layer being absent or already prod-shaped. Those explicit prod DSNs may use Compose interpolation defaults (for example, `${DATABASE_URL:-.../app}`) so intentional prod overrides remain reachable, but the preflight resolves the expression and still rejects `app_dev` / `app_test`. This is channel-aware resolution of one shared rule, not a per-channel behavior split.

Explicit overlay DSNs do not suppress structural `env_file` chain validation. Even when
`DATABASE_URL` and `DB_DSN` are declared with channel-correct values, the preflight still
fail-closes on declared required layers that are missing, unreadable, or have unresolvable path
expressions, because Compose must still resolve and load the service's `env_file` chain safely.

**Deploy preflight uses the same Compose interpolation boundary.** The production deploy wrapper
passes `config/deploy/prod.env` as Compose's `--env-file`; Compose therefore uses that file instead
of the repository-root `.env` for interpolation. The pending-retry preflight resolves the same
effective `DATABASE_URL`/`DB_DSN` expression with repository-root dotenv loading disabled, so a
reachable DSN from an unrelated `.env` cannot make the preflight disagree with the Compose run it
is guarding. Values supplied by the invoking environment or the selected deploy env file are
treated as opaque; only defaults written in the Compose expression are recursively interpolated.

**Enforcement:** `app/release_channels/channel_isolation_preflight.py` is a read-only preflight guard that fail-closes when a compose overlay's effective env bindings do not match the intended channel. It is invoked:

- by `scripts/test/test_ui_doctor.sh` (and therefore `make test-ui-doctor`) before any Docker or network check;
- by `make check-test-channel` via `tests/release_channels/test_channel_isolation_preflight.py`;
- and should be called at the start of `promote-to-test` / `execute-promotion` before any stack mutation.

The guard is **read-only**: it reports and fail-closes; it never edits operator files. When it fails, the operator must correct the compose overlay to match the intended channel before proceeding.

### Environment:-vs-env_file: blank-override clobber invariant (Issue #4230)

Independent of the DSN/`PKM_ENVIRONMENT` isolation guard above, a service's compose `environment:` block always wins over its `env_file:` chain for the **same key**, whatever value it resolves to — including an accidental blank one. `scripts/lib/deploy_channel_compose.sh` deliberately never passes the governed runtime env file as a Compose CLI `--env-file` (that would expose DSNs to Compose interpolation, #3875), so an overlay entry shaped like `${VAR:-}` interpolates to an empty string against the invoking shell and **silently shadows** whatever value the same key would otherwise receive from the service's `env_file` chain. This crash-looped `heimdal-capture-watch` on every dev-channel deploy until commit `f95a6811` deleted the offending `environment:` entries.

**Enforcement:** `app/release_channels/channel_isolation_preflight.py::check_environment_env_file_clobber` detects this shape for every `CHANNEL_SERVICES` service (channel-agnostic — it only compares an override's resolved value against the same key's env_file-chain value, not which channel a binding belongs to). It inspects the **merged** base-plus-overlay per-service `environment:` mapping (Compose merges these per key, overlay wins), so a blank override inherited from the base `docker-compose.yaml` is detected even when the overlay never redeclares the key — or omits the service entirely (#4613). A literal explicit value (including a deliberate literal `""`, e.g. the test channel's fail-closed `WATCHER_VAULT_PATH: ""`) is never flagged — only a value containing a shell-interpolation token (`$...`) that resolves to an empty string while the env_file chain would otherwise supply a non-empty value counts as a clobber.

`scripts/dev_test_environment_clobber_preflight.py` wraps the check for `scripts/deploy_channel.sh`'s `dev` and `test` channel `deploy` actions, invoked before `write_pin` / migration execution. The wrapper resolves Compose interpolation against the same sources as the real invocation — the selected `--env-file config/deploy/<channel>.env` layered under the invoking shell, never the repo-root `.env`, which a `--env-file` replaces (#4613). The invocation point keeps the same placement and read-only, deploy-only-by-contract posture as the pre-existing prod-only pending-retry preflight (`prod_pending_retry_preflight`, #3903). It is deliberately not wired to the prod channel or to `rollback`: prod already carries an analogous, DSN-scoped resolver call (`prod_pending_retry_preflight` / `app.release_channels.channel_isolation_preflight.resolve_effective_dsn`), and rollback must stay ungated so the prior stable ref is always recoverable ([Rollback contract](DEFINE_ROLLBACK_CONTRACT.md)).

## Promotion model

This section owns the repository's current production promotion policy. It separates authorization
from physical running-prod observations, which remain in the infrastructure current-status view.

### Current: protected `stable` authority

Issue #6228 adopts `main` → `dev` → `test` → `stable` from ADR-0068 D4. Normal production
advancement requires candidate C to be equal to or an ancestor of the current `test` ref, trusted
green DEV and TEST evidence for C/D, a fresh durable signed functional PASS from `promote-to-test`,
and explicit human approval of the complete plan. A descendant advancing `test` does not invalidate
that evidence. An arbitrary `main` HEAD, smoke-only result or matching source tree is insufficient.

The operator advances protected stable through a PR whose head is C. GitHub's generated merge M
must have parents exactly `[S, C]` and the same tree as C, where S is the approved stable baseline.
M records the protected transition; it never qualifies a new M image or runtime version. Physical
deployment uses the exact tested C/D. The existing plan carries these inputs and independently
checked PR output; its contract and STARTUP-04 v2 receipt define the binding without a new registry.

#### Current migration reversibility applicability

Migration-reversibility classification remains an operator-safety policy for production.
Before a migration is run against the active `app` DB under
compose project `pkm-prod`, it must be classified as reversible or forward-only. An
unclassified migration blocks the current prod migration operation. A forward-only migration
requires an explicit operator decision before it runs.

The current baseline now enforces that check in the canonical production startup path: the
production Compose overlay supplies the production-only gate marker and target identity, while
`scripts/run_migrations.sh` resolves and classifies the pending migrations before the first
`alembic upgrade head`. Unclassified migrations fail closed, and forward-only migrations require a
decision token bound to `pkm-prod/app`, the current database revision, and the exact pending
migration contents. The production deploy path in `scripts/deploy_channel.sh` checks the live
pending migrations through a read-only probe before writer stop on every PROD deploy,
including when the Git migration delta is empty. The probe runs the resolved candidate
image's migration graph against pkm-prod/app, not the still-pinned prior image. A result with no pending
forward-only migration needs no acknowledgment, even when the deploy also adds or changes
classification metadata for an already-applied migration. When the probe finds pending
forward-only migrations, the operator acknowledgment and the matching target-bound token are both
required before writer stop.

The approved plan records its full migration delta and acknowledgements, bound by the reviewed
plan digest. The deploy receipt retains that approval and functional receipt identity. This makes
the existing migration policy auditable; it does not replace the live target-bound decision token
or change which production database the startup gate protects.

The read-only `cutover_readiness` preflight is local/CI evidence only, not a deployment or migration
receipt. When Alembic reports more than one current head, it treats the union of their ancestor
sets as already applied; only revisions outside that union are pending. It therefore does not
misclassify an already-applied merge parent as pending.

Source adoption supersedes ADR-0040 §1–§2. It does not move an existing ref, reconcile ancestry,
install tooling, produce a functional receipt or claim a physical cutover. Fresh live readback and
the operator gates below remain necessary for any actual promotion.

On 2026-12-17 (#6836) the `stable` line of 2026-06-14 (`e2892b18f`, the v6.1 Wave 1 promotion and its
rollback) was merged into `main` with a merge commit. The merge changed no file; it made that `stable`
commit an ancestor of `main`, which candidate admission requires. `stable` itself did not move. Such a
reconciliation must be merged with a merge commit, because a squash or rebase drops the ancestry.

On 2026-12-18 (#6850) `stable` was moved to record what PROD actually runs. PROD had been deployed on
2026-08-28 from `a5df4ffa`, which never entered `stable`, so the promotion tooling would have derived
PROD's migrations from a June baseline. A protected PR merged `a5df4ffa` into `stable` with a merge
commit (`2c234a02b`) whose tree equals that of `a5df4ffa`. That PR could not pass `pr-contract` (2,815
carried commits), so the owner approved a one-time removal of the required status checks for that
merge only; the protection was restored identically 22 seconds later. The new `stable` was then merged
into `main` with a merge commit that changed no file. From then on a PR to `stable` whose head is on
`main` skips only `pr-contract`'s commit scan (#6847).

The next promotion (#6938) recorded TEST source `9e543afcc` on `stable` as merge commit
`01f1206b3`. Both parents were already on `main`, but candidate admission requires the merge
commit itself. The reconciliation in #7006 joined that history without changing the tree of
its `main` parent. The resulting candidate still needs DEV and TEST qualification.

The promotion in #7034 recorded TEST source `972020db1` on `stable` as merge commit
`c5db013fe`. Its parents were already reachable from `main`, but the merge commit itself was
missing. The #7037 reconciliation joins that history without changing the tree of its `main`
parent. The resulting candidate still requires DEV and TEST qualification.

Promotion #7050 recorded TEST source `24ae5d7f7` as protected merge `3e8d75e05`.
Although their trees match, the next candidate must include the merge itself. Reconciliation
#7055 preserves both parents and leaves the application tree unchanged. The resulting
`main` commit requires its own DEV and TEST qualification.

Promotion #7093 recorded TEST source `e0f1b24d3` as protected merge `08e18f896`. Reconciliation
#7116 joins that merge to `main` in the same way, without changing the application tree.

Promotion #7124 recorded TEST source `2318505df` as protected merge `0cd1a9be3`. Reconciliation
#7129 joins that merge to `main` in the same way, without changing the application tree.

Promotion #7195 recorded TEST source `771a7c97c` as protected merge `e158ed810`. Reconciliation
#7213 joins that merge to `main` in the same way, without changing the application tree.

**Reproducibility invariant.** A checkout must remain reconstructible from committed Git state,
with a clean working tree. `prod_ref_fitness.py` retains that read-only guard, now defaulting to
`stable`. This checkout fitness result does not qualify generated M or replace pinned C/D evidence:

```
python -m app.release_channels.prod_ref_fitness <prod-checkout> --promotion-ref stable
```

### Deployment model switch and identity limits

The promotion authority above decides **which SHA** prod may run; the deployment model decides **how**
that SHA becomes live. Until a channel's cutover receipt exists (fleet-model fitness PASS recorded in
`ops/deployments/<channel>-latest.json`), its observed model remains checkout. Existing ordinary
restart and governed recovery keep their own contracts. Normal forward promotion refuses checkout
mode before the stable PR, because running generated M would not preserve tested source C.
After an actual prod pinned-image cutover receipt exists, deployment bumps the exact C/D image pin
and recreates through `scripts/deploy_channel.sh`. A plan cannot declare that cutover into existence.

### Green channel refs and production eligibility

[ADR-0068](../adr/ADR-0068-continuous-dev-delivery-flow.md) (owner-directed 2026-10-18, parent #6207) sets
the chain as `main` → `dev` → `test` → `stable`. `dev` and `test` are refs the post-merge controller
advances on green verdicts. `test` is the UAT stage. `stable` advances only from a `test`-passed candidate
through the human-approved promotion below. Repository adoption in #6228 supersedes ADR-0040 §1–§2;
physical activation and observed acceptance remain separate.

Repository support for the `dev`/`test` part is implemented in #6226. The existing trusted-main
verdict workflow owns the narrow ref writer: exact green dev acceptance advances `dev`, and a green
test deployment with the same candidate's retained dev-green receipt advances `test`. Missing refs
are created from that proof; existing refs move only by non-force fast-forward. A documented owner
Issue can pin `dev` while later candidates and deployments continue. The
[deployment owner](../deployment/DEPLOYMENT_AND_ENVIRONMENTS.md#ci-deployment-automation-posture-1)
defines hold activation/readback and replay recovery. Repository proof does not establish live
ref activation or grant the controller production authority. #6170/#3347 retain their activation
and release gates.

`app.release_channels.stable_promotion` validates the approved existing plan before a protected PR
and again for deployment. `scripts/deploy_channel.sh deploy prod`, `make deploy-prod` and the
native host adapter require that plan and exact C/D before secret access or activation. The
operator's production read context must supply the required protected-branch and Actions metadata;
the controller's Actions-write/Contents-read client is not inferred to grant that authority.
Denied or unavailable evidence refuses admission. No credential provisioning or live effect is
performed by the read-only validator.

## Promotion contract

Automatic non-production delivery is implemented separately: an admitted merged-main SHA/digest
runs through the existing native `dev` then `test` operations with existing secrets only. Each
operation must pass health/version, fleet/UI smoke and the fixed isolated PG profile before its
committed receipt. The two stages use the same immutable image, distinct disposable PG/vault
resources, and profile results bound to SHA/digest/channel/operation. Missing, smoke-only, foreign
or indeterminate verification cannot advance the candidate. Cleanup and interruption recovery stay
under the native lock/journal and touch only that attempt's resources. A failed candidate does not
veto later candidates. Manual request/receipt compatibility and automatic bootstrap, forward-only
migration and production refusal remain intact.

The [actual both-channel receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5675#issuecomment-6105991683) under #5675 verifies equivalent native PostgreSQL
coverage at one admitted immutable candidate, with both stages committed and owned cleanup complete.
It supports retirement of the duplicated PostgreSQL PR job. Permanent controller activation and
its installed/loaded source are recorded separately on #5675. Native PG/smoke does not establish
production eligibility or replace the functional promotion-test receipt. The separate nightly PG
policy is not an approval gate for ordinary automatic dev/test candidates. Physical mechanics are owned by
[Deployment and Environments](../deployment/DEPLOYMENT_AND_ENVIRONMENTS.md#build-once--promote-model).

The production phases below are the current repository policy. Live execution still requires
their actual evidence and operator authority; a source merge is not a promotion receipt.

Promotion turns the approved TEST-qualified candidate into the authorized production version.
It has four explicit phases:

1. **Prepare.** Diff TEST-qualified source C against current protected stable baseline S. Bind
   image D, trusted green TEST evidence and the signed functional PASS. Enumerate:
   - code delta (commits/PRs included);
   - migration delta (schema changes to apply to the current `app` DB under compose project `pkm-prod`);
   - config / settings delta;
   - risk notes (flags, known regressions, acceptance-criteria status of included PRs).
   The prepare phase produces a complete **promotion plan** for explicit human approval. Its
   digest binds the reviewed narrative and inputs, including every migration acknowledgement.
2. **Execute.** Revalidate eligibility and approval, advance `stable` through the protected PR with
   head C, and record verified M. Deploy exact C/D through the existing script/native adapter,
   applying only reviewed migrations to `pkm-prod/app`. M never substitutes for tested C/D.
   Promotion is operator-triggered, not background automation.
3. **Verify.** Confirm live source C/image D, retained S/M admission, health, status, smoke and
   functional outcomes. Health must be green against [HEALTH.md](../HEALTH.md) before acceptance.
4. **Rollback (conditional).** Only an observed effect needing recovery invokes the existing
   governed rollback contract. The protected rollback PR must merge and its result be fetched and
   recorded before reversible downgrades; retain the failed-promotion source for those files, then
   update the checkout before restart. Pinned-image recovery uses the recorded previous-good
   artifact. Forward-only migrations retain their operator caveats and uncertain-commit gates.

Production promotion trigger is **manual, single-user**. The operator decides when to promote to production; a PR merge or CI result does not trigger it.

Automatic post-merge non-production verification under #5675 uses the existing private native
controller to deploy one successful `main` build to dev and then test at the same source SHA and
immutable image digest. Each stage requires channel health/version/UI checks and the shared
PostgreSQL acceptance profile. The profile runs candidate tests with disposable operation-scoped
PostgreSQL resources and a scratch vault; persistent channel databases, vaults and deployment
credentials are unavailable to that test process. Ordinary dev/test stages and their forward-only
migration classification require no additional operator acknowledgement. A failed stage prevents
that candidate from advancing; an interrupted operation is reconciled through its exact native
identity, and an ordinary failed candidate does not veto later candidates.

This non-production result does not trigger production deployment or alter the production
promotion contract. A native PG/smoke receipt alone cannot produce the governed
`ops/test-promotions/` verification receipt; that receipt still requires its existing functional
verification contract. The PostgreSQL PR job is retired only after actual equivalent native
execution has passed in both channels. The bounded nightly lane remains separate.

### Protected-branch promotion invariant

`origin/stable` is a protected branch (`enforce_admins: true`; required status checks: `smoke`, `smoke-docker`, `pr-contract`; PR required). **Direct pushes and refs-API updates are rejected.**

Every stable-ref movement — whether forward (promotion) or backward (rollback) — proceeds through a governed PR targeting `stable`. The PR must pass all three required status checks before an operator merges it. This is non-negotiable; the protection must not be weakened.

### Ancestry preflight invariant

Before normal forward stable advancement, `execute-promotion` verifies:

```bash
git merge-base --is-ancestor origin/stable <candidate-sha>
```

If this check fails, promotion aborts fail-closed with a reconciliation-PR instruction. Promotion cannot proceed until `stable` is an ancestor of the candidate.

Read refs and ancestry freshly. Source adoption does not repair missing or divergent stable
history. Reconciliation must be separately reviewed into `main` and complete the DEV/TEST path
before the resulting TEST-qualified candidate is eligible; no force update or tree-only
qualification is allowed.

## Rollback posture

- The previous stable ref is always resolvable (recorded as `stable-prev` pointer file in `ops/promotions/` before any stable movement).
- Rollback proceeds via a **governed revert PR targeting `stable`**, not a direct ref write. The revert PR must pass the same required status checks as a promotion PR. Merge, fetch and record its result before reversible downgrades, retain the failed-promotion source while those migration files are needed, then update to the merged rollback checkout before restart. This preserves the accepted [PR #1721 correction](https://github.com/RasmusTho/agentic-pkm-mvp/pull/1721); `stable-prev` remains the ref-restoration anchor.
- Pinned-image recovery uses the recorded previous-good source/image digest under its existing operator, migration and runtime-floor gates. A new rollback merge is not an implicitly qualified image, and normal current-TEST eligibility is not borrowed as recovery authority.
- Migrations are classified at promotion time as **reversible** or **forward-only**. Forward-only migrations are allowed but require the operator to acknowledge that rollback cannot restore DB shape.

Physical previous-good recreation in `scripts/deploy_channel.sh` uses the same Model Access
configuration rule for explicit rollback and automatic startup-failure recovery. An existing valid
protected path-reference file is revalidated through the exact four-key allowlist and retained, so
modern required Product callers keep their configured route. Missing or invalid optional input
clears inherited references for legacy recovery; it never admits malformed keys, selects a new
model/capability, changes embedding identity, or provisions access. A runtime env alias to the
protected Model Access file remains a refusal.

Failed supervised native deploy children report only a finite allowlisted gate stage and
`command_failed` class directly to the existing native journal socket using one nonblocking
datagram, independently of the service's nulled stdout/stderr. Missing, malformed, or
ambiguous stage markers yield `unknown`; raw child output, arguments, environment, endpoints,
paths, and secret values are discarded. An absent, refused, or full journal socket is best-effort
diagnostic loss; it does not retry, delay, or replace the original deployment refusal. The stage
identifies the primary script gate even when
automatic recreation also fails. This diagnostic is advisory: exact same-operation reconciliation,
quiescence proof, lock retirement, and terminal receipts retain their authority. Repository merge
does not establish live DEV, TEST, or PROD acceptance, or diagnose an earlier failure whose stage
was not captured.

An exception escaping the complete Linux inherited-worker guard reports only the latest fixed,
allowlisted guard checkpoint through the same one-datagram emitter. The checkpoint identifies the
guard group reached (`config_runtime_file_binding`, inherited owner FD/inode/flock, active
journal/operation, selector and capture/migration agreement, selected image file protocol, database
target binding, password source/read, credential-free database input, selected BWS consumer scope,
or password equality); it does not establish the cause or authorize a repair. A successful guard,
including a recovered optional absence, emits no checkpoint, and the original guard refusal remains
the caller's result.

### Runtime floors constrain which images are valid rollback targets

Rollback is a tag-bump, but not every previous tag is a legal target. A shipped **runtime
floor** recorded in instance state names the minimum image capability that may run, and the
runtime refuses an older one rather than starting degraded.

Currently recorded floors:

| Floor key | Value | Shipped by | Blocks |
| --- | --- | --- | --- |
| `minimumRuntimeSchema` | `mvr-05` | MVR-05A8 (#4582), on the MVR-01B/01C floor mechanism | scalar API/worker startup before binding-keyed DB/outbox authority |
| `minimumRuntimePrincipal` | `mvr-03` | MVR-03 (#3857) | a credential-only image with no delegated-principal producer |
| `minimumRuntimeSchema` | `mvr-06` / `mvr-06d` | MVR-06A (#3863) / MVR-06D (#3866), opt-in per channel | pre-MVR-06 images / every MVR-06A–06C image (registry v3 → v4) |

`minimumRuntimeSchema` is written only inside the proved host-global deployment window. The
wrapper resolves the effective channel Compose graph, requires a DB-role declaration for every
service, stops every client except the unique migration runner, proves Docker/native quiescence and
an empty PostgreSQL client-session population, then records the floor before migration or runtime writes.
Consequently an image without the binding-aware compatibility ingress and worker gate is not a
legal rollback target even when its tag remains available. The wrapper identifies that capability
by the target tree's `app/instance/mvr05_cutover.py` marker; the older generic
`app/instance/runtime.py` is not evidence that an image can honor this floor.

`minimumRuntimePrincipal` is set together with the private delegated operator-role cutover only
when a channel deployment carries the explicit `MVR03_PRINCIPAL_CUTOVER=1` opt-in. The governed
dev/test/prod channel files each declare that their Docker-published API is not a proven loopback
listener; the deployment wrapper resolves that channel declaration and passes the same posture to
the single-process floor/role cutover. A pre-MVR-03 image cannot resolve a principal at all, so
`app/instance/runtime.py::_require_runtime_floor` refuses it during scalar-rollback preflight,
*before* any legacy projection is materialized. The compatible path is roll-forward: the prior
image's final credential/auth revision is exported under lock and reconciled into the same
role id, and an ambiguous or divergent lineage fails closed without overwriting either side.

A floor is lowered only by a later explicitly verified reversible migration. Rolling the
`stable` ref back does not lower it, and forward-only acknowledgement at promotion time does
not authorize crossing it. The automated cutover operations live in
`docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md :: Minimum runtime schema floor` and
`:: Minimum runtime principal floor`.

### Vault is not release state

The real prod vault is the operator's authored content. It is **never rewound by a release rollback operation**. Rolling back the `stable` ref and reversing DB migrations does not alter vault notes, companion notes, or any operator-authored file under the vault root.

This is a deliberate invariant: the vault is a human cognitive surface, not a deployment artifact. Release operations (promote, rollback) are scoped to code, DB schema, and runtime artifacts only. Note-level undo is a vault-level concern (operator action or vault history), not a channel-level concern.

## Verification path (pre-merge, per task)

This capability is docs-authoring at this stage. Task-level verification lives in the task files under this directory once [feature-breakdown](../../.codex/skills/feature-breakdown/SKILL.md) runs. Expected task-level `Verify:` shapes:

- Behavioral ACs pointing at integration tests that exercise the **target-state, unshipped** channel-isolation split (e.g. a dev process cannot connect to the planned `pkm_prod`, a dev write cannot hit `vault/`).
- Non-behavioral ACs pointing at doc writeback anchors (this README, ENVIRONMENTS.md update), at the promotion skills under `.codex/skills/`, and at the promotion plan shape when produced.

## Validation / acceptance path (post-merge)

Capability-level acceptance — the point at which the operator can honestly claim the system is usable — requires the following observable conditions, not a single test:

- A **stable build** is running against the real vault and has run unsupervised for a bounded soak window (measured, not asserted).
- A **dev session** on its isolated runtime host has exercised schema change, vault reset, and runtime restart without altering prod state.
- A **promotion** has been performed end-to-end (prepare → execute → verify → accept) with a recorded plan and verification receipt.
- A **rollback** has been performed at least once in a controlled setting, with the migration reversal path exercised.

These accumulate as validation receipts on the parent feature issue (per [feature-breakdown SKILL.md §Real-life evidence surfaces](../../.codex/skills/feature-breakdown/SKILL.md)) before any owner-doc promotion claims "release channels are supported."

## Promotion skills

The repo-local operator skills now exist as downstream governance artifacts. This spec still owns the
capability boundary and invariants; the skills consume those contracts rather than redefine them. One
skill per job, per the human-first one-agent-one-job principle:

- `prepare-promotion` — produce the promotion plan (code/migration/config delta, risk notes, AC status).
- `execute-promotion` — move the `stable` ref, apply migrations, restart prod.
- `verify-promotion` — post-promotion health, status, and smoke checks.
- `rollback-promotion` — merge governed rollback PR, update prod to merged `origin/stable`, reverse reversible migrations, restart.

The skills remain downstream artifacts. Their shape is specified in the task files and the skill
entrypoints under `.codex/skills/`, not redefined here.

## Out of scope

- **Multi-vault hot/cold decomposition in prod.** A known future direction (flagged by the operator 2026-04-21): prod will eventually host multiple vaults to separate hot working surfaces from cold archival surfaces. The release-channels capability must not foreclose this but also does not implement it. Channel identity today is one-vault-per-channel; the multi-vault-per-channel shape will be a later capability that extends this one.
- **Multi-user coordination.** Single-user remains the only operating stance (per user stance). Invariants above are written to be multi-user-compatible but no multi-user work is scheduled.
- **Hosted deployment, secrets management, CI/CD-driven release.** Out of scope for this single-user wave. If the system later runs on shared infrastructure, those capabilities will extend, not replace, this one.
- **Vault-level rollback.** The vault is authored content; release rollback does not rewrite it.
- **Feature flags as a release-channel substitute.** Flags are fine-grained runtime toggles, not a replacement for channel-level isolation.

## Relation to other capabilities

- **[ENVIRONMENTS.md](../ENVIRONMENTS.md)** owns environment selection (`PKM_ENVIRONMENT=dev|prod`) and path scoping. This capability extends that model with channel identity, DB-per-channel, and promotion/rollback contracts. ENVIRONMENTS.md must be updated in the same change that creates this spec to drop the "deployment automation OoS" line (which is now partially superseded) and to point operators here for channel-level questions.
- **[LOCAL_TEST_BOOTSTRAP](../LOCAL_TEST_BOOTSTRAP/)** continues to own the `test` channel's bootstrap golden path. The **target-state, unshipped** DB-per-channel split adds the planned `pkm_test` rule.
- **[HEALTH.md](../HEALTH.md)** owns the health contract used during the verify phase of promotion.
- **[DB_SCHEMA.md](../DB_SCHEMA.md)** owns schema definition; migration reversibility classification lives there, referenced during the promotion prepare phase.
- **v6.0 priorities** ([V60_COGNITIVE_SUPPORT_PRIORITIES.md](../plans/V60_COGNITIVE_SUPPORT_PRIORITIES.md)) are orthogonal to this capability. Release channels unblock the operator from actually running the system while the v6.0 priorities continue being built. Without release channels, every v6.0 priority destabilizes the same running instance the operator is trying to use.

## Task files

This README is the capability boundary. Task files under this directory are now authored and should
be treated as the bounded specification set for the release-channels capability:

- `DEFINE_CHANNEL_IDENTITY.md` — channel identity, code ref, DB, vault, runtime-artifact mapping.
- `SPLIT_POSTGRES_PER_CHANNEL.md` — the **target-state, unshipped** `pkm_prod` / `pkm_dev` / `pkm_test` logical databases, connection-string resolution through the environment resolver, migration entry points.
- `DEFINE_PROMOTION_PLAN_CONTRACT.md` — shape of the promotion plan produced by `prepare-promotion`.
- `DEFINE_MIGRATION_REVERSIBILITY_CLASSIFICATION.md` — forward-only vs reversible migration classification and where it's declared.
- `DEFINE_CONCURRENCY_RULE.md` — separate checkouts for prod and dev processes; how this is actually arranged on a single machine.
- `DEFINE_ROLLBACK_CONTRACT.md` — previous-stable resolution, migration reversal, acceptance of vault immutability.
- `UPDATE_ENVIRONMENTS_DOC.md` — cross-doc consistency with [ENVIRONMENTS.md](../ENVIRONMENTS.md) after this spec lands.

Feature acceptance, operator validation receipts, and any remaining follow-up issue work still live
outside this README.
