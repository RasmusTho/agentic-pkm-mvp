---
name: Deploy Karakeep As A Managed Service
description: Define a reproducible private-service manifest and health, restart, update, and backup contracts without committed secrets.
task_id: KMA-02
source_anchor: "docs/audits/APP_MCP_CONNECTIVITY_2026-07-07.md :: §5 B2"
parent_capability: Karakeep Mimer Acquisition
prerequisites: [KMA-01]
depends_on: [DEFINE_READING_SOURCE_AND_CANDIDATE_CONTRACT]
can_parallelize_with: [FETCH_KARAKEEP_READING_EVIDENCE]
---

# Deploy Karakeep As A Managed Service

## Purpose

Make the selected self-hosted source operable and observable without turning machine-specific endpoint
or credential values into repo truth. The supported private roles are `ygg-dev`, `ygg-test` and
`ygg-prod`; Demerzel/Mac mini is the authenticated controller. Repository delivery establishes the
deployment path, not a live installation or the KMA-06 source-to-candidate acceptance on #3367.

## What This Task Does

Add the repo-owned deployment manifest/runbook integration, pinned image policy, durable volumes,
health/readiness check, restart behavior, backup/update procedure, and fail-loud startup validation.
Configuration references existing secret/env mechanisms; committed fixtures use placeholders only.
The service is Heimdal's external source dependency; Mimer has no direct Karakeep connection.

## Concretely

A standard service lifecycle can start, stop, inspect, update, and restore Karakeep. Heimdal fetch
does not run unless health is green; Mimer consumption of already-published evidence remains
available when the service is down. Logs and rendered configuration are secret-safe.

### Private channel placement and prerequisites

Use `scripts/karakeep-deploy <dev|test|prod> --revision <installed-control-checkout-SHA>`.
The command selects the exact SSH alias, holds the existing host-secret controller admission,
checks only the two service consumers, and calls the existing root-only BWS supervisor socket.
The command never moves a Mimer channel pin or starts a
Product worker. Install the reviewed code in the existing root-owned control checkout and refresh
the installed launcher from `scripts/postgres_deploy_service.py` before requesting Karakeep actions.
The existing supervised encrypted-reader unit must be active with its channel configuration;
there is no generic VM secret helper, direct BWS writer, or VM admin token.

Qualification remains an operational action outside Git. Preserve the existing controller
`qualification.json` and its accepted host-custody model described by the current #5667 receipt;
do not attest executable confinement. On each target, install root-owned mode-0600
`/etc/yggdrasil/karakeep/<channel>.json`, with exactly `channel`, `server_url`, `qualification_ref`,
and `qualified_at`, plus the optional `sso` object described under
[Sign in with SSO](#sign-in-with-sso-optional-off-by-default). The reference must be a redacted #3367 operations comment and the UTC ISO time
must be current (within 24 hours for a new installation/restart request). Record host/engine and
control-checkout identities, SSH/sudo and reader readiness, port ownership, private forwarding
qualification, selected credential status, and the scope of the authorization without endpoint or
credential values. Actual preflight also checks the host role, local Docker socket, unchanged
manifest at the selected revision, project containers/volumes and exclusive loopback port ownership.
`server_url` may name only an observed SSH local forwarding route on loopback with a port in
1024–65535; it does not change the host's loopback-only port-3000 publication. Use a distinct local port
for each simultaneous browser tunnel. Docker and Compose commands receive no reader credential.

The finite BWS bindings in `config/secrets/host_secret_contract.json` are channel identities under
the `non-prod` project for DEV and TEST and the `prod` project for PROD. The SSO client secret is the
exception: it is one shared identity, mirrored in both projects. Each channel has these grants.

| Identity | Consumer | Delivery / purpose |
| --- | --- | --- |
| `karakeep.session-token` | `karakeep-service-web` | `/run` web handle as `NEXTAUTH_SECRET` |
| `karakeep.search-token` | `karakeep-service-web`, `karakeep-service-search` | Separate `/run` handles as `MEILI_MASTER_KEY` |
| `karakeep.oauth-client-secret` (optional) | `karakeep-service-web` | `/run` web handle as `OAUTH_CLIENT_SECRET`, only when `sso` is configured |
| `karakeep.api-key` | `heimdal-karakeep-fetch` | Issuer-created `KARAKEEP_API_TOKEN`; never a service credential |
| `karakeep.account-pass` | `karakeep-account-setup` | Password for subsequent authorized account setup/recovery only |

On the controller, `scripts/secrets prepare-karakeep dev` creates only absent service keys through
the existing writer; reruns preserve them. Use the same command with `test` or `prod` on first setup.
PROD preparation requires controller qualification. Before preparing PROD, confirm the database is new or its original keys are present. For an
existing installation with missing keys, stop and recover its own keys from custody. Never copy
session, search or encryption keys, credentials or volumes between installations.
After qualification and preparation, run `scripts/karakeep-deploy prod --revision <installed-control-checkout-SHA>`.
Check the committed receipt, both healthy containers, private forwarding and supervised restart
with retained data. This does not enable scheduled acquisition.
No acquisition API key or account password is required to start the service. Existing malformed
keys refuse preparation; imports cannot replace retained service keys. Generic `generate`/`rotate`
policy remains unchanged. Account password and issuer-generated API key imports use
`scripts/secrets import <channel> <identity> --stdin`, with exact in-memory input and no raw output.
The account-setup consumer receives only the password; it cannot borrow service or acquisition
keys. Account identity and Heimdal's `KARAKEEP_BASE_URL` remain qualified operational inputs outside
Git. Karakeep issues the account and API key after service startup; account/issuer automation is not
implemented by this service module.

For separately authorized setup/recovery, the operator may use public
`resolve_host_secret_values(channel=<dev|test|prod>, consumer="karakeep-account-setup", provider="bws", ...)`
with the matching channel reader and an admitted check operation. It returns only that consumer's
logical password value in memory and grants no issuer call or write. Normal BWS writes still use
`scripts/secrets import --stdin`. Initial setup may keep the generated password in memory, obtain
issuer success, then import it; API-key issuance/import is separate. Do not use the generic
`host_secret_bootstrap --provider bws` consumer-launch CLI or direct SDK calls for this operator
read; that launch remains refused outside its existing MARR exception. This is the finite setup
consumer's operator path, not another runtime or provider-account administration grant.

For DEV, prepare the two service keys, qualify the existing dev reader/host/config, then run
`scripts/karakeep-deploy dev --revision <installed-control-checkout-SHA>` from the controller.
For TEST, independently qualify its host, reader, identities and forwarding route, then use the
same command with `test`. Inspect the value-free terminal receipt and live health/readback on the
exact host. A successful TEST installation proves service operation only: KMA-06 still requires
real source → Heimdal published evidence → Mimer review-required candidates, separate cursors,
replay and no automatic promotion. Fixture tests, DEV success, and a healthy web root cannot close
#3367 or #5667.

## Why This Matters

The acquisition worker cannot be more reliable than its source service; explicit durability and
health behavior prevent an unavailable or half-upgraded source from looking like an empty feed.

## SBS Impact

Platform and Operations owns the service lifecycle; Heimdal/EBF owns source acquisition and
Security owns secret custody. The boundary change adds finite channel consumer grants;
Mimer continues to consume published evidence only. No Product semantic or public-ingress change.

## Restart / Durability Posture

Service restart preserves database/assets volumes. A failed migration/update leaves the previous
version recoverable under the runbook. Worker cursor state is separate and is not stored in the
container lifecycle.

The repo-owned manifest is [`docker-compose.karakeep.yml`](../../docker-compose.karakeep.yml): a
pinned image (`ghcr.io/karakeep-app/karakeep:<version>`), the durable named volumes `karakeep-data`
(bookmarks/assets) and `karakeep-meilisearch-data` (search index), a web-root healthcheck, and
`restart: on-failure` for crashes within an admitted runtime. Docker does not start these containers
when its daemon restarts ([Docker restart policy](https://docs.docker.com/engine/containers/start-containers-automatically/)).
The governed unit alone admits daemon/VM startup after reader and journal checks. Its Docker
dependency/restart binding and Docker/multi-user enablement ensure rehydration is not bypassed by
retained container environments. Preflight also rejects a retained autonomous-restart policy.
Compose uses projects `karakeep-dev`, `karakeep-test` and `karakeep-prod`, so actual volume
names have the corresponding project prefix. The web and search env handles are distinct root-owned
mode-0600 files in mode-0700 `/run/yggdrasil/karakeep/<channel>`; no persistent ordinary env file is
filled from [`config/karakeep.env.example`](../../config/karakeep.env.example). The standard Docker
service configuration contains the environment needed by those containers and is private host
operational state; never print `docker inspect` without field selection or rendered Compose config.
The reader credential and Heimdal token never enter these containers. The service binds to
loopback only — there is no public ingress. The fail-loud gate
`app.heimdal.karakeep_service.assert_fetch_ready` refuses Heimdal acquisition when a required config
reference is absent or health is red, while Mimer replay of already-published evidence is unaffected.

### Backup / update / rollback runbook

The lifecycle uses the existing VM channel mkdir/flock lock and DeployJournal transitions. It
persists the activating boundary before systemd/Compose effects and records committed only after
both service health states, private bindings, images/volumes and the web probe pass. Loss after
activation retains the pending receipt and channel lock; neither healthy containers nor a timeout
clear it. A rerun reconciles the exact operation ID and immutable request, without creating another
worker. On PROD, omit `--operation-id` for fresh work. Supply it only for recovery of an existing
operation on that channel. Caller observation has a ten-minute window with backoff; expiry returns a typed pending
failure and releases the caller's lock handle without clearing durable admission. A later status
request can still join the same operation. Unknown state requires authoritative recovery of that original operation; there is no
force/retry override or automatic compensation.

A boot may start between the host's read-only preflight and its durable sent deployment request.
Known refusals before installation admission are bound and fsynced in a finite `refused` namespace
of the same DeployJournal, without changing installation/boot receipts or their locks. This
namespace has no worker or service-effect transition. Exact-ID status finishes interrupted refusal
evidence and returns `aborted`; a lost acknowledgment therefore clears host admission without
replaying deployment. Absence of such a bound request never proves rejection. A refused ID cannot
later become a deployment, and a changed plan cannot borrow its receipt. One cooperating host
controller has at most one unresolved request; no additional writer or authority registry is added.
The existing dispatcher's bound-configuration guard is mandatory in every Karakeep supervisor
producer. It runs inside new-request refusal handling and again at worker admission before
credentials/service effects. Boot, preflight and already-admitted request paths still fail closed
on configuration drift. Only bound pre-effect refusal status can reconcile without the changed
configuration; it never turns an accepted or absent operation into an abort.

The existing `bws-owner` lock marker durably binds Karakeep's finite deploy/boot actor, channel and
operation ID. After a terminal receipt, status/retry reconciles only that actor's free matching
lock with the existing Linux reconciliation/atomic-retirement helpers before returning terminal
success or replacing its proof. A live kernel holder, pending operation, foreign marker or
malformed marker refuses reconciliation. PostgreSQL's legacy empty-marker reconciliation cannot
borrow a Karakeep or token-push marker. A crash after canonical lock retirement may leave a detached
value-free tombstone; it cannot occupy the admission slot or become another actor's authority.

- **Restart / boot:** an explicit controller rerun re-resolves service keys and preserves data.
  The installed `yggdrasil-karakeep-<channel>.service` boot unit calls the existing reader supervisor
  to rehydrate `/run` handles after tmpfs loss. Boot requires a committed prior installation and
  its unchanged request/check-out binding. Attempts use a separate boot namespace of the same
  existing DeployJournal protocol and the same VM channel lock. Boot outcomes never replace the
  installation request or terminal ID needed after a lost controller acknowledgment. A pre-effect
  refusal remains retryable once contention clears; a pending boot refuses another boot or
  installation mutation. Boot reuses the approved persisted route and does not require daily requalification
  of that unchanged boot input. Missing keys, pending operations and competing channel locks refuse
  service mutation. Verify the new terminal receipt and both service health states after restart.
- **Backup:** separately authorize maintenance on the exact host and acquire the existing channel
  lock. Stop/quiesce the two services in project `karakeep-<channel>` and snapshot both
  `karakeep-<channel>_karakeep-data` and `karakeep-<channel>_karakeep-meilisearch-data` volumes. For
  each volume, mount it read-only in an approved archive helper and use `tar czf` into an
  owner-controlled backup destination. Verify a nonempty archive with `tar tzf` before accepting
  it; protect source data backups separately from BWS custody. Resume through the reviewed lifecycle
  and verify health plus retained bookmarks. This slice adds no archive/restore command.
- **Sign in with SSO:** see [the section below](#sign-in-with-sso-optional-off-by-default) for setup,
  account linking, an SSO outage and rollback.
- **Withdraw PROD activation.** After reconciling any pending operation, take the channel lock
  under authorized maintenance, disable the `yggdrasil-karakeep-prod.service` boot unit and stop
  both services in `karakeep-prod`. Verify the loopback listener is gone. Preserve both volumes,
  the journal and original PROD keys. Requalify before reactivation. Leave Mimer pins unchanged.
- **Update / rollback:** image upgrade and data restoration are outside #6014. Review a pinned
  manifest/lifecycle change and take a verified backup before any future version change. Rollback
  requires an authorized known-good version compatible with retained data; if restoration is needed,
  stop/quiesce the exact channel, restore both verified volume archives, and rehydrate service
  credentials through the governed lifecycle. Never use `down -v` or create replacement credentials
  to mask a failed startup. Verify the exact image, healthy services and expected bookmarks.

#### Sign in with SSO (optional, off by default)

[ADR-0072](../adr/ADR-0072-glamdring-sso-for-agent-and-owner-sign-in.md) decides that the family signs in
to Karakeep through the shared sign-in service. Without an `sso` object in the host settings, both
container files are the same as before, even if the client secret is already stored. Turning SSO on in
a channel needs the owner's approval for that channel.

**Before turning it on,** check in the sign-in service that:

- each e-mail address belongs to exactly one person, and people cannot change their own address.
  Karakeep links a sign-in to the local account with the same address and trusts the sign-in service
  to have verified it. Anyone who can choose their own address could open another person's account.
- the channel has its own provider and client ID. Never reuse a client ID between DEV, TEST and PROD.
- the redirect address is exactly `<server_url>/api/auth/callback/custom`.
- only the people who should use Karakeep may use the application.

**Turn it on:**

1. Store the client secret with `scripts/secrets import <channel> karakeep.oauth-client-secret --stdin`.
   The identity is shared, so all three providers use the same client secret value. Importing a new
   value affects every channel at its next deploy or boot.
2. Add `sso` to `/etc/yggdrasil/karakeep/<channel>.json`, with exactly these fields:

   ```json
   {
     "discovery_url": "https://<sign-in host>/<provider path>/.well-known/openid-configuration",
     "client_id": "<client ID for this channel>",
     "provider_name": "<text on the sign-in button>"
   }
   ```

3. Renew `qualified_at` and `qualification_ref`, then run the normal `scripts/karakeep-deploy` command.
   An incomplete `sso` object, a discovery address without HTTPS or a missing client secret is refused
   before any container changes. The button text may hold letters, digits, spaces, `.`, `_` and `-`.
4. Sign out of Karakeep first, or use a private window: a browser that is already signed in links the SSO
   identity to that open account, whatever its address is. Then sign in once with SSO and once with the local password. Check that both open the same account with its
   existing bookmarks.

The web container then gets the OAuth settings, `OAUTH_ALLOW_DANGEROUS_EMAIL_ACCOUNT_LINKING=true` and
`DISABLE_SIGNUPS=true`. The search container gets none of them.

**Accounts.** An existing local account is linked at the first SSO sign-in if its stored address is the
SSO address in lower case. Karakeep compares exactly but lowercases the SSO address, so an account stored
with capital letters is refused until its address is corrected. SSO never creates an account, because sign-ups are off. To add a person, a
Karakeep administrator creates the account with the same address in the admin page; this works while
sign-ups are off.

**If the sign-in service is down,** use the local password. Local sign-in stays on: the deployment never
sets `DISABLE_PASSWORD_AUTH`, and the host settings have no field for it. Keep every local password.

**Turn it off:** remove the `sso` object, renew the qualification and deploy again. Both container files
return to their earlier content. Accounts, bookmarks and volumes are kept, and the stored client secret
may stay. Also remove `sso` before rolling the
deployment tooling back to a version without SSO support; that version refuses the unknown field.
If the client secret is stored in only one project, or the copies differ, deployment is refused even when
SSO is off. Import it again to repair the copies.

**Ending one person's access.** Removing a person in the sign-in service, or turning SSO off, stops new
SSO sign-ins only. An open Karakeep session is a signed cookie that lasts until it expires, and the local
password and the person's Karakeep API keys still work. To end access at once, remove the person's route to the loopback service. Do not
delete the Karakeep account for this purpose: that also deletes the person's bookmarks.

## Acceptance Criteria

- [ ] Deployment pins an explicit image/version and declares durable volumes, healthcheck, and
  restart behavior. Verify: `tests/ops/test_karakeep_service_contract.py::test_service_manifest_is_pinned_persistent_and_health_checked`.
- [ ] Startup fails before acquisition when required config references are absent or health is red.
  Verify: `tests/ops/test_karakeep_service_contract.py::test_unhealthy_service_blocks_heimdal_fetch_not_mimer_replay`.
- [ ] Committed manifest, rendered test config, and logs contain no credential or private endpoint
  value. Verify: `tests/ops/test_karakeep_service_contract.py::test_service_manifest_is_health_checked_and_secret_free`.
- [ ] Backup/update/rollback steps name durable data and a verification check. Verify: doc writeback
  at `docs/KARAKEEP_MIMER_ACQUISITION/DEPLOY_KARAKEEP_AS_A_MANAGED_SERVICE.md :: Restart / Durability Posture`.

## How to Verify (Pre-Merge)

- `pytest -q tests/ops/test_karakeep_service_contract.py`
- `python3 scripts/docs_guard.py`

## Out of Scope

Choosing or publishing the private endpoint, credential values, DNS/firewall changes, public ingress,
Karakeep product customization, and interactive MCP configuration.

## Related Docs

- `docs/adr/ADR-0049-heimdall-ingestion-organ-and-v1-uiux-enactment.md`
- `docs/ENVIRONMENTS.md`
- `docs/runbooks/` deployment patterns

## Related GitHub Issues

Issue #3373 after KMA-01; parallel with KMA-03. TCD hint: Sonnet/standard model, medium reasoning;
mechanical deployment with high-value secret and rollback checks.
