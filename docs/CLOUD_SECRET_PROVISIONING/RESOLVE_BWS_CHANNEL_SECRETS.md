---
name: Resolve BWS Channel Secrets
description: Add fail-closed Linux BWS lookup while preserving the Mac Keychain adapter.
task_id: BWS-01
github_issue: 5677
source_anchor: docs/CLOUD_SECRET_PROVISIONING/README.md :: Fixed constraints
parent_capability: CLOUD_SECRET_PROVISIONING
prerequisites: []
depends_on: []
can_parallelize_with: []
---

# Resolve BWS Channel Secrets

## Purpose

Linux channel processes need the accepted BWS store, while Mac-hosted processes must retain the delivered Keychain path. This task adds the provider seam and active identity mapping while preserving all existing environment grants. It also defines one bounded non-environment file-delivery route for required channel-scoped `postgres.password`; it does not expose the password through an environment binding.

## What This Task Does

Add explicit provider selection for Keychain and BWS. Implement the stable owner-only agent-host operation lock and value-free pending-operation journal used by every supported secret check/write, token push, and deploy dispatch. All operations acquire the same exclusive lock before BWS or remote state observation; the pending journal survives process loss and blocks new work until reconciliation. The operation lock is acquired before a VM per-channel lock. The VM BWS reader remains read-only; an SDK project listing may contain only the configured channel project or both canonical projects. Runtime lookup validates the selected project's exact name, ID, and organization, requires that entry to be present, and fetches only the requested item from that project. Peer-project visibility is not required. Selected deployment reads run only through the agent-host controller, with no direct VM deployment bypass.

The journal records a non-secret operation ID, operation kind, target identity/channel, and stage before external mutation; append a terminal receipt only after an authoritative terminal result. Its file and parent directory are owner-only, outside Git and iCloud. This local lock serializes only cooperating entrypoints on this host; it cannot fence another host, a direct BWS client, or a provider request already sent. A released OS lock does not clear a pending journal record. Recovery is operation-specific: BWS-02 may reconcile a shared import with a fresh stdin value only after all previous sends are authoritatively terminal; BWS-03 requires a durable same-ID remote terminal receipt agreeing with the encrypted-generation pointer; BWS-04 bootstrap needs an authoritative terminal provider result plus the item carrying its operation ID in non-secret metadata; deploy needs its durable remote same-ID terminal receipt. Unknown, absent, or mismatched evidence blocks later operations; a pointer or VM lock snapshot alone is insufficient. No out-of-band BWS write may run while a journaled operation is active or pending. Fixed constraint 14 of the capability spec records the accepted Demerzel login Keychain custody and sole supported normal writer, human break-glass and deliberate same-user bearer residual. No separate writer daemon or shared fencing is required for this one-owner setup; reassess before extra operators/controllers or prod secrets requiring confidentiality. This does not establish externally fenced parity or broader live qualification. Direct VM deployment and secret-resolution bypass remain unsupported.

The VM BWS token is read only through `BWS_ACCESS_TOKEN_FILE`, whose value is the systemd credential path `$CREDENTIALS_DIRECTORY/bws-machine-account-token`; a repository-managed unit/drop-in supplies it through `LoadCredentialEncrypted=bws-machine-account-token:<encrypted-current-source>`. A missing or unreadable file fails before provider access. The VM reader is read-only and is invoked for selected deploy consumers only under the requesting agent-host controller operation lock; it does not hold admin authority or authorize a direct VM deployment bypass. A reader may list its selected project alone or both projects. Runtime lookup always validates and selects the configured channel project and keeps provider response values in memory only.

## Concretely

A dev lookup for openai.api-key selects shared/openai.api-key in non-prod. A prod lookup for heimdal.raw-store-key selects shared/heimdal.raw-store-key in prod. A reader may see one or both store projects; code rejects a channel/project mismatch and never substitutes the selected channel. Mac configuration selects Keychain and retains the existing Keychain item naming until a separately governed migration.

## Why This Matters

Without an explicit project and consumer boundary, a non-prod deployment could read production credentials or a process could receive secrets outside its declared allowlist. An implicit Keychain fallback on Linux would conceal a missing BWS configuration and prevent fail-closed behavior.

## Acceptance Criteria

- [ ] The Linux BWS adapter resolves only the active identity and project for the requested channel and consumer.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_bws_lookup_uses_scoped_active_identity`
- [ ] Unknown provider, wrong project, missing item, malformed value, and provider failures fail closed without exposing a canary value.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_bws_backend_failure_is_redacted_and_fail_closed`
- [ ] Mac Keychain lookup remains available with its existing key identity and redaction behavior.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_keychain_backend_remains_available_and_backend_failure_is_redacted`
- [ ] Contract validation rejects duplicate or undeclared secret identities and does not grant a consumer outside its existing binding list.
  - Verify: `tests/ops/test_host_secret_contract.py::test_bws_identity_scope_is_closed_and_consumer_grants_are_preserved`
- [ ] Secret checks and deployment-selected BWS reads use the shared agent-host operation lock; process/transport interruption leaves pending state that blocks later reads/writes/deploys until reconciliation.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_agent_host_operation_lock_serializes_bws_and_deploy_entrypoints`
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_pending_operation_journal_blocks_after_process_interruption`
- [ ] The shared owner-only lock serializes all supported secret, token-push, and deploy entrypoints; operation journal records survive process loss and only matching authoritative readback can close a pending mutation.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_agent_host_operation_lock_serializes_bws_and_deploy_entrypoints`
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_pending_operation_journal_blocks_after_process_interruption`
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_pending_operation_requires_matching_operation_id_readback`
- [ ] The contract states that the local lock coordinates cooperating entrypoints on one host only and does not claim cross-host/provider fencing; the parent records the accepted normal-writer model and same-user residual separately from broader live qualification.
  - Verify: doc writeback at `docs/CLOUD_SECRET_PROVISIONING/README.md :: Fixed constraint 14`
  - Verify: [owner normal-writer acceptance receipt on #5667](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114787299)
- [ ] The required channel-scoped PostgreSQL password is explicitly file-delivered and the closed consumer list maps exactly to the six authorized Compose services; no existing environment grant changes.
  - Verify: `tests/ops/test_host_secret_contract.py::test_postgres_password_contract_is_file_only_and_consumer_set_is_closed`
  - Verify: `tests/ops/test_host_secret_contract.py::test_existing_consumer_environment_grants_are_unchanged`
- [ ] BWS lookup consumes the token only from `BWS_ACCESS_TOKEN_FILE` at `$CREDENTIALS_DIRECTORY/bws-machine-account-token` and fails before provider access when the systemd credential is missing or unreadable.
  - Verify: `tests/ops/test_host_secret_bootstrap.py::test_missing_bws_access_token_file_fails_before_provider_request`

## Repository interface

BWS-01 supplies the repository lookup and admission boundaries. This does not qualify a live
machine account, install a systemd unit, or activate BWS deployment. BWS-02, BWS-03 and BWS-04 own
those subsequent callers and their operation-specific terminal verifiers.

- `resolve_host_secret_values` in `app/ops/host_secret_bootstrap.py` requires an explicit
  `keychain` or `bws` provider and returns only the selected consumer's logical identities in
  memory. BWS uses the shared controller's `check` admission. Keychain retains its existing
  per-consumer accounts and compatibility checks. BWS uses one active item per logical identity.
- The value-free command `python -m app.ops.host_secret_bootstrap --provider bws --check
  --channel dev --consumer <declared-consumer>` reads non-secret `BWS_READER_PROJECT`,
  `BWS_PROJECT_ID`, and `BWS_ORGANIZATION_ID` settings. The project name must be `non-prod` or
  `prod` as fixed by the requested channel. The pinned Bitwarden Python SDK authenticates in
  memory with no state file. Its organization inventory may contain only the configured channel
  project or both canonical projects; every listed project must belong to the configured
  organization, and the configured project ID must match the requested channel's project name. It
  lists value-free identifiers, requires the selected
  identity to belong only to that project, and fetches only that item; access to the peer project
  does not widen the runtime lookup. PostgreSQL password validation accepts the existing nonempty
  one-line printable UTF-8 value, including ordinary spaces; it imposes no API-key length limits.
  Both identifier and response membership must match the selected project.
- `BWS_ACCESS_TOKEN_FILE` must equal `$CREDENTIALS_DIRECTORY/bws-machine-account-token`.
  The file must be an owner-readable regular file, private to root/the service owner, with no
  symlink or hardlink. Token-valued environment variables are never consumed. Linux CLI calls
  require explicit provider selection; the existing Mac launcher retains its Keychain path.
  BWS command launching through that legacy materializer is refused; BWS-04 owns deployment.
- `HostSecretController` uses the stable owner-only directory
  `~/.local/state/yggdrasil/secret-controller`, one OS lock, and an append-only, fsynced
  `operations.jsonl` journal. Acquire host admission before any VM lock. `admit` persists the
  operation ID, kind, channel/target and prepared stage before yielding. Call `prepare_mutation`
  before a send. Exceptions and process death do not clear pending state. `finish`/`reconcile`
  require matching operation ID, kind, target, terminal result and operation-specific evidence
  source; the downstream adapter must authenticate durable remote/provider terminal evidence.
  There is no CLI for asserting a terminal result. Unknown, corrupt or mismatched evidence
  keeps admission blocked. A completed read can close its own check because it has no mutation.
  A pointer snapshot or released lock cannot close token-push or deploy operations.

The controller serializes cooperating callers on one host only. Parent #5667 still owns the
accepted normal-writer model and its same-user residual, plus remaining broader live qualification.
No separate writer daemon or shared fencing is required under that one-owner acceptance.
The six PostgreSQL consumer mappings are file-only contract declarations; BWS-04 owns their
Compose and database startup wiring. Protected production-key rotation/deletion has no entrypoint
in this read-only slice and remains refused pending the separately governed owner policy.

## How to Verify (Pre-Merge)

Run the named tests in tests/ops/test_host_secret_bootstrap.py and tests/ops/test_host_secret_contract.py. Verify provider/project scoping, existing Keychain compatibility, exact file delivery, and that deployment-selected VM reads occur only through the agent-host coordinated path. Do not access live BWS or a live VM.

## Out of Scope

- BWS account, project, machine-account, or live VM provisioning.
- Admin writes, secret generation, token transfer, and PostgreSQL Compose changes.
- General environment-consumer grant changes; only the explicit `postgres.password` file-delivery consumer contract defined above is added.

## Related Docs

- docs/CLOUD_SECRET_PROVISIONING/README.md
- docs/LOCAL_SECRET_PROVISIONING/README.md
- config/secrets/host_secret_contract.json
- app/ops/host_secret_contract.py
- app/ops/host_secret_bootstrap.py

## Related GitHub Issues

GitHub issue: #5677; parent #5667 retains integrated and live operator acceptance.
