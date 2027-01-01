State: SoT v5.5 baseline (details align with ARCHITECTURE/STATUS).
# Security

Lightweight policy for local and CI runs.

<!-- SECTION:SECURITY:BEGIN -->
## System-wide credential access

Every credential has one owner contract that declares its consumer, execution host and channel,
approved store, scope, binding, lifecycle, and qualification evidence. That contract and its owner
documents decide access; an agent's model, task, or repository identity does not grant access by
itself. Agents use the approved consumer or tool path and receive only the result needed for the
task. Keep raw values in the approved store and inside the authorized process boundary. Never place
them in model context, chat, command arguments, unapproved environment variables, logs, screenshots,
receipts, Git, CI output, Builder Vault, issues, pull requests, or memory.

Use `.codex/skills/secret-routing/SKILL.md` to find the existing owner path and
`.codex/skills/secret-management/SKILL.md` for cross-owner policy or access changes. Fail closed
when ownership, consumer binding, or authority is absent; do not add broad fallback access or a
parallel secret store. Prefer existing stores and interfaces. Security work must not add a service,
account, subscription, credential copy, or recurring human step unless the owner contract shows it
is required and an authorized decision accepts that cost. Keep verification to evidence that can
change the decision; never weaken a boundary to save tokens or operator time.

`scripts/secrets route <channel> --consumer <consumer>` (#6241) prints only local declared BWS
metadata for declared environment consumers and PostgreSQL file consumers. It does not read secret
values, contact BWS, grant access, or verify live access. An undeclared channel/consumer or an
unsupported command stops at that metadata refusal; it does not authorize a value-reading substitute.

The [2026-10-18 credential-route review](audits/SYSTEM_WIDE_CREDENTIAL_ROUTES_2026-10-18.md)
records the inspected repositories, per-consumer routes, evidence limits, and exact remaining gaps.
It is an advisory snapshot. Its tables confer no grants, establish no new store, and do not replace
credential owners. A service being active proves neither BWS access nor integrated acceptance.

## API keys & endpoints
- Store keys (`OPENAI_API_KEY`, `DEEPSEEK_API_KEY`) only in a local `.env` file where the owner contract permits it, or in the approved secrets manager. Never commit them to Git, CI logs, or docs.
- `LLM_PROVIDER=mock` is the CI default, so no external keys are needed for tests.
- Integrated Runtime v1 still exposes non-UI local services on trusted interfaces by default: the FastAPI runtime starts `uvicorn` on `0.0.0.0:8000`, Compose publishes the API host port to container port `8000`, and Ollama sets `OLLAMA_HOST=0.0.0.0:11434`. Dev/test Companion UI launchers bind the browser UI to `127.0.0.1` by default and require `CUI_BIND_LAN=1` for LAN/Tailscale UAT; the production launcher rejects that flag and publishes only loopback. This is not an internet-ready security boundary.
- For Companion UI non-loopback UAT, set `CUI_BIND_LAN=1` deliberately on dev/test only. API and Ollama host binding changes are runtime/config changes and should be made deliberately outside the Companion UI launcher default.
- Do not expose the API, Ollama, or Companion UI to untrusted networks without an explicit access-control boundary such as an SSH tunnel, VPN, or reverse-proxy design with auth and TLS.

## Delegated local operator principal (MVR-03, shipped)

An API key is a **credential**, and `appInstallId` is **instance identity**. Neither is a
principal. MVR-03 (#3857) ships the missing producer: a private, versioned delegated
operator-role record that governed operations resolve a principal from.

Shipped mapping — `app/instance/local_operator_principal.py`, `app/auth.py`:

- The record lives at `<instance-state>/agentic-pkm/local-operator-principal.json` under the
  MVR-01 instance-state boundary: mode `0600` inside a mode-`0700` directory, written through
  a lock + atomic-replace + `fsync` path. Native installs use the same layout in private
  app-data. It carries its own schema (`agentic-pkm.local-operator-principal.v1`), a
  monotonic revision, and migration provenance.
- `local_operator_role_id` is CSPRNG-minted and opaque. It is **not derived** from the
  credential, from its fingerprint, from `appInstallId`, or from any path.
- Four **server-derived** subjects can map to that one role: `trusted_loopback` (bindable when
  the operator declares a loopback-local listener at bootstrap, and re-proved on **every
  request** from the effective client host before it is ever used — the request-path proof is
  what enforces it, the bootstrap flag only decides whether the subject exists),
  `trusted_companion_proxy` (the immediate peer is the server-configured,
  middleware-validated Companion UI container), and
  `api_key_credential` (the configured #2223 key, matched by non-reversible fingerprint —
  the raw key never reaches durable state, a log, a receipt, or a cache key), and
  `remote_mcp_grant` (ADR-0070: established only by the separate remote MCP ingress after it
  verified the host grant; bound only by the governed `principal-add-subject` command, never by
  bootstrap or cutover). A fifth subject, `agent_sso_token` (ADR-0072), is established only after
  the runtime verified an agent's token and found the agent on the host-owned list for that same
  request. It acts for the same role but is never stored in the role record. A proxy,
  forwarding, or client header can claim none of them; `resolve_auth_subject` and
  `require_loopback_or_api_key` share one decision path so the admitting subject and the
  admission decision cannot diverge.
- Configuring or rotating an API key binds the credential fingerprint to the **same** role id
  and does not disable the already-supported loopback/proxy subjects. Only an explicit
  governed posture change (`revoke_subject`) may drop one, and it is atomic. The only subject a
  governed `add_subject` may bind afterwards is `remote_mcp_grant`; revoking it refuses the next
  remote request, while revoking the host grant remains the authoritative remote kill.
- An explicitly added human or agent role receives a **distinct** principal id; roles never
  merge or alias.
- **Fail-closed principal resolution.** A governed operation with no resolved
  principal/delegated role fails closed — there is no anonymous fallback and no
  "derive it from the instance" branch. Multiple ambiguous credentials, any other
  zero-credential non-loopback posture, unsafe ownership or mode, missing durable storage,
  and a partial record each raise `PrincipalPreflightError` carrying an explicit
  provisioning action.
- The instance identity is carried separately in every snapshot and can never derive, equal,
  or substitute for a principal.

Selection carries no authority. The active-context selection bearer
(`docs/contracts/ACTIVE_CONTEXT_SET.md :: ActiveContextSet`) is an expiring capability used
*in addition to* the #2223 gate; it stores no action, write class, or permission, and GOV
authorizes every binding independently per call.

### devUI loopback-published gateway admission (#4841)

The production devUI read transport uses a narrower subset of the delegated local subjects. Its
browser boundary is the explicitly rendered host publish
`COMPANION_UI_BIND_HOST=127.0.0.1` → `127.0.0.1:8113:8113`, not the gateway container's
`HOST=0.0.0.0` listener and not the request peer observed inside Docker. Missing, wildcard,
non-loopback, mixed-resolution, or unresolvable declarations leave ordinary Companion health
available but keep the devUI gateway routes unavailable. Port `18000` remains direct API
health/version diagnostics only; it is not a supported devUI browser origin.
The canonical production Compose file fixes both sides of that producer pair to loopback. Every
production producer — the deploy wrapper, `make prod-up`, the `make prod-start-full` chain through
`scripts/start_full_system.sh`, and `scripts/prod/start_midgard_ui.sh` — fails before Compose
mutation if the publish or process declaration is absent, ambient, wildcard, or otherwise drifts
from the exact pair; the UI launcher also rejects `CUI_BIND_LAN=1`.

The gateway admits only a local loopback `Host` with no forwarded identity header, including
`Forwarded`, every `X-Forwarded-*` name, and `Via`. It proxies exactly GET
`/api/devui/overview` without a query and GET `/api/devui/focus` with one nonempty `subject`
query. It rejects unknown devUI paths, wildcards, duplicate/extra query keys, and every write verb.
Each admitted call is a new server-side request built from the configured API origin plus that
exact path/query; inbound `Host`, API key, authorization, forwarding, client-IP, and proxy headers
are never copied upstream.

FastAPI rejects forwarded identity before resolving a subject. It then admits either the existing
direct-loopback + local-Host path or the exact server-derived result
`resolve_auth_subject(request, None) == SUBJECT_TRUSTED_COMPANION_PROXY`. API-key subjects,
arbitrary bridge/LAN/Tailscale peers, and missing or unresolvable Companion proxy configuration
fail closed. #4841 supplies transport only: it adds no page/static route and no remote
browser mode; presentation consumer #4836 must reuse this boundary unchanged.

## Least privilege
- The Postgres account (`DATABASE_URL`) uses `app:app` for local dev. In production create a dedicated role with only the required `INSERT/SELECT/UPDATE`.
- CLI smoke commands append to the JSONL audit log (`INDEX_OUTBOX_PATH`). Runtime watcher/worker flows use the DB outbox; keep database permissions minimal and scoped to the outbox/index tables.

## Secrets in CI
- GitHub Actions jobs use ephemeral job tokens and, for the optional Project projection, the
  existing App private-key/installation-token path. `PROJECT_TOKEN` is a legacy reference, not an
  active grant. Provider keys are not required for the synthetic BWS tests below. Follow
  `docs/development/GITHUB_GOVERNANCE_SETUP.md :: token-isolation` for the separate token scopes.
- `requirements.txt` lists public packages; no private indexes are used.
- BWS deployment tests use fake provider/transport adapters and synthetic canaries. CI does not
  contact BWS, install VM tokens, start a database, or qualify a live channel. Compose checks render
  configuration only; the PostgreSQL entrypoint fixture exercises upstream startup branches with
  fake binaries and verifies both `POSTGRES_PASSWORD` and `PGPASSWORD` are absent from server
  process environments. The upstream fixture requires Bash 4.2+; hosted Linux CI supplies that proof.
- Governed Linux database DSNs are credential-free. The only PostgreSQL password source is the
  authorized tmpfs Compose secret, read by the shared resolver in process memory. Raw provider or
  driver failures are not output. Durable deployment journals and request bindings contain identifiers
  and stages only. The admin credential stays on the designated agent host; VM readers use encrypted
  systemd credentials through a file handle. See `docs/CLOUD_SECRET_PROVISIONING/README.md` for
  the accepted normal-writer model and remaining broader live qualification on #5667.
- The [2026-10-11 owner receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5667#issuecomment-6114787299) accepts Demerzel login Keychain custody
  of the only active admin machine-account token and `scripts/secrets` as the sole supported normal
  writer. VM accounts remain read-only; the human Organization Owner is break-glass. Deliberate
  same-user code can retrieve the bearer and write outside the controller: this is an accepted
  residual, not process isolation or externally fenced parity. No separate writer daemon or shared
  fencing is required for this one-owner setup. Reassess before extra operators/controllers or prod
  secrets requiring confidentiality. Locks, parity/history checks, unknown-outcome pending state,
  and terminal receipts still govern supported operations; broader live qualification remains open.

## Logs & PII
- See `docs/PRIVACY.md` for masking policy. Default rule: no raw customer/note text in `extra`.
- Health/agent errors should log stack/exception names only; avoid dumping HTTP payloads.

## Next steps
1. Define and implement a post-v1 remote-access capability slice with real auth, TLS, and a reviewed exposure model. Remote/online access is not a config flip on the current trusted-LAN runtime.
2. Wrap external calls with `CircuitBreaker` + `timeout_wrapper` to avoid DoS via hanging requests.
3. If the project later wants an automated localhost-only posture check, add the enforcement first and document the exact command then. No such pre-commit check exists today.

## Auth And Rate Limiting

Current implementation:
- API key auth is implemented via `app/auth.py` and the `X-API-Key` header
- auth is disabled when no API key is configured
- state-changing Companion vault selection and initialization routes preserve unauthenticated
  loopback-local operation, but reject non-loopback requests unless `API_KEY` is configured and the
  request supplies the matching `X-API-Key` header
- the Companion UI same-origin proxy forwards the browser client address for vault select,
  initialize, and browse routes. The runtime honors `X-Forwarded-For` only when the immediate peer is
  loopback or is listed in the opt-in `COMPANION_TRUSTED_PROXY_HOSTS` allowlist, so a configured
  same-host docker-bridge gateway can preserve loopback-local operation without letting arbitrary
  callers spoof loopback.
- agent sign-in with SSO access tokens (ADR-0072) is implemented in `app/api/agent_sso.py` and is off
  unless `MIMER_AGENT_SSO_CONFIG_PATH` names a host-owned file; see the next section
- rate limiting is implemented via `slowapi` where routers apply explicit limit decorators

### Agent sign-in with SSO tokens (ADR-0072)

The sign-in service says *who* an agent is. The runtime decides what the agent may do.

- **Off by default.** Without `MIMER_AGENT_SSO_CONFIG_PATH`, an `Authorization` header is ignored and
  loopback and API-key behaviour is unchanged. No channel sets the variable yet; enabling it in a
  channel is a separate rollout.
- **Configuration.** One JSON file, owned by the runtime user with mode 0600:
  `schema` (`mimer_agent_sso.v1`), `channel` (`dev`, `test` or `prod`; must match the running channel),
  `issuer`, `audience`, `jwks_url` (both URLs `https`), and `agents`, a list of
  `{subject, name, scopes}`. `subject` is the stable subject from the provider, never a name or
  e-mail. `name` is the runtime's own label for logs and receipts. Real values stay on the host, not in
  this repository.
- **A presented token is always judged.** An invalid token gets 401, a valid token for an unlisted
  agent or an ungranted route gets 403, and a token that cannot be checked gets 503. None of them
  falls back to loopback or the API key in the same request.
- **Checks.** Asymmetric signature (RS256, ES256, ES384, ES512; RSA keys of at least 2048 bits), exact
  issuer, exactly this channel's audience, expiry, and a lifetime of at most 10 minutes. The accepted
  clock difference is 60 seconds.
- **Outage.** Signing keys are cached and refreshed every 5 minutes. If the sign-in service is down,
  cached keys keep working for at most one hour; after that agent tokens get 503. Keys are downloaded
  in a thread of their own, one download at a time, so requests without a token never wait for the
  service, even if a download hangs, and the owner cannot be locked out.
- **Revocation.** The agent list is read on every request. Removing an agent from the file refuses its
  next request, also when the sign-in service is down.
- **Scopes.** `SCOPE_ROUTES` in `app/api/agent_sso.py` is the complete list of routes that an agent
  can reach (`docs/contracts/MIMER_CLIENT_CONTRACT.md` section 4). Local administration refuses an
  agent, whatever address it calls from.
- **Attribution.** Admissions are logged with the agent name. Refusals are logged with a reason, and
  with the agent name once the agent is identified. Token material is never logged. A capture's `capture.inbox.appended` event names the agent.
- **What this does not do.** Routes that need no authentication today still need none. A token
  identifies and restricts the agent that presents it; it does not stop a caller that presents none
  (`docs/contracts/MIMER_CLIENT_CONTRACT.md` section 9, F2).

### Owner sign-in to remote MCP with SSO tokens (ADR-0072)

The remote MCP server can use one SSO provider as its authorization server instead of its embedded one
(ADR-0070). The token checks, key cache and outage behaviour are the ones above, from the shared
`app/middleware/sso_tokens.py`.

- **Off by default, one mode at a time.** The embedded server is used unless the server's OAuth config
  has an `sso` setting. No channel has it. The setting is read at startup, so a change needs a restart
  of `remote-mcp` and `remote-consent`.
- **Setting.** `python -m app.remote_mcp.oauth use-sso` writes `issuer`, `jwks_url` (both `https`),
  `audience` and `owner_subject`, and `use-embedded` removes them. `audience` is the connector's own
  client ID in SSO; the provider is used for nothing else, and each channel has its own. An incomplete
  setting stops startup and never falls back. An image from before this mode refuses the changed
  config, so an image rollback needs `use-embedded` first. Both commands also repair an incomplete
  setting; every other field must still be valid. `provision` refuses to replace an existing config
  that is damaged or has the setting.
- **Provider requirements.** Access tokens live at most 10 minutes. Refresh is between Claude and SSO.
- **Who gets in.** Only `owner_subject`. Any other correctly signed identity gets 403, an invalid token
  gets 401 with a pointer to SSO, and a token that cannot be checked gets 503.
- **What is served.** The protected resource document names SSO. The embedded token, metadata and
  consent routes answer 404.
- **Revocation.** The runtime grant is read on every request and is still the authoritative stop.
  **An SSO session does not end when a grant is replaced**, unlike embedded tokens. After a suspected
  leak: revoke the grant, end the owner's session and tokens for the connector in SSO, wait 11 minutes
  so that issued tokens expire (10 minutes plus the clock tolerance), and only then issue a new grant.
- **Outage.** When SSO is down, the connector is refused once its token or the cached keys expire. Local
  access does not depend on it.
- **Return.** `use-embedded` and a restart restore the embedded server with its client and token records.
  The connector in Claude must be set up again for the server it then points to.

### Agent sign-in to BuilderOps with SSO tokens (ADR-0072)

The BuilderOps control plane can admit agents with SSO tokens beside its credential manifest. The token
checks, key cache and outage behaviour are the ones above, from the shared
`app/middleware/sso_tokens.py`.

- **Off by default.** SSO is on only when `BUILDEROPS_AGENT_SSO_CONFIG_FILE` names a host-owned file. No
  deployment sets it yet. Turning it on also needs the file mounted read-only in the API container; that
  is part of the rollout.
- **Configuration.** One JSON file: `schema` (`builderops_agent_sso.v1`), `issuer`, `audience`,
  `jwks_url`, and `agents`, a list of `{subject, id, principal, scopes, repositories}`. Optional
  `all_repositories` and `principal_kind` (`agent` or `service`) follow the manifest's rules. The provider
  must be used for BuilderOps only.
- **File access.** The list holds no secrets, but it grants access. Only the host administrator may be
  able to write to it; the service does not check the file mode.
- **Agents only.** The whole list is refused if an entry is a person, uses a person's principal, reuses a
  manifest credential's `id` (also a revoked one), or asks for `owner_outcomes:confirm`, `issue_delivery:approve` or
  `inquiries:approve`.
- **Answers.** 401 for an invalid token, 403 for an unlisted agent or a missing scope or repository, and
  503 when the list is unusable or the token cannot be checked. A refused token is not tried any other way.
- **Emergency access.** Manifest credentials are checked first and never depend on SSO or its list. Keep at
  least one working operator credential there, with a principal that no agent uses, because the rate limit
  is per principal.
- **Revocation.** Remove the agent from the list. Its next request is refused, also when SSO is down.
- **Rollback.** Unset the variable and restart the API. The manifest is unchanged by SSO.
- **Durable content.** While SSO is on, text that contains a signed token is refused like any other
  credential.

Current configuration surface:
- `API_KEY`
- `COMPANION_TRUSTED_PROXY_HOSTS` (comma-separated trusted proxy IPs/hosts/CIDRs whose
  `X-Forwarded-For` value may be used for Companion vault-route loopback/auth decisions)
- `rate_limit_enabled`
- `rate_limit_default`

Operational stance:
- default to auth disabled for loopback-local operation unless explicitly configured
- non-loopback use of state-changing Companion vault selection/initialization requires `API_KEY`
  and should fail with `401` when missing or invalid
- docker-bridge or reverse-proxy deployments may add only the Companion gateway/proxy hop to
  `COMPANION_TRUSTED_PROXY_HOSTS`; do not add broad untrusted LAN ranges unless that network is an
  intentional trusted proxy boundary
- rate limiting should protect public API surfaces without blocking internal trusted automation

Delegated background-runtime role (MVR-06A, #3863, shipped):
- Producer: `python -m app.instance.runtime background-authority-cutover` is the only producer of
  background identity. It runs inside the proved MVR-01B stopped deployment window, after the
  MVR-03 principal and MVR-05 floor exist, and is opted into by `MVR06_BACKGROUND_CUTOVER=1`
  (`scripts/lib/instance_state_deployment.sh`, which always passes `--bootstrap-kind
  existing-install`). Channel and native bootstrap are, for now, operator-run invocations of the
  same command with `--bootstrap-kind channel|native`; a fresh channel or native install without
  that run stays on the pre-floor legacy path. The `tests/_mvr06_background_harness.py` fixtures
  drive that command rather than seeding state. The lifecycle supervisor never mints an identity of its own.
- Durable authority state: one CSPRNG-minted opaque `background_runtime_role_id` in the private,
  versioned, mode-`0600` record `background-runtime-role.json` beside the MVR-03 principal record
  (`app/instance/background_authority.py`). It records schema, revision, `delegator_role_id` (the
  MVR-03 `local_operator_role_id`), scopes, `auth_epoch`, status, and delegation provenance. It is
  never derived from `appInstallId`, a credential, a human identity, or a path; the delegator's role
  id, not its credential revision, is pinned, so API-key rotation does not invalidate it.
- Least privilege: the scopes are exactly `queue.claim_ack`, `receipt.write`, `settings.reload`,
  `watcher.ingest`, and `worker.dispatch`. A scope outside the operator's delegable set exceeds the
  delegator; an operator-only scope (for example `instance.admin` or `content.governed_write`) is
  over-broad; a missing scope is partial. The role grants no content-write, intent-administration,
  or principal-management authority.
- Startup preflight: once `minimumRuntimeSchema=mvr-06` is recorded, the `watcher` and `worker`
  consumer preflight (`python -m app.instance.runtime preflight`, run by compose before each
  process) requires one complete role and intent lineage and refuses a missing, stale (delegator is
  not the current operator role), ambiguous (role id equals a foreground principal), over-broad,
  partial, unsafe-mode, or revoked delegation, so no background process starts or dispatches under
  it. The foreground `api` preflight does not depend on the background role. Before the floor the
  legacy path is unchanged.
- Auth-epoch revocation: `background-role-revoke` is the GOV revocation producer; it advances
  `auth_epoch` and marks the role revoked, so the next background start fails preflight.
  `background-role-redelegate` is the governed recovery and mints a new role id at the next epoch
  under the current operator; it never replaces an active, valid delegation. MVR-06A has no
  running-lifecycle supervisor, so a revocation takes effect at the next background start; draining
  running lifecycles on an epoch change is the MVR-06B continuous-reconciliation contract.
- Receipts carry opaque role ids, scopes, epoch, revisions, and provenance only, never a host path,
  credential, or binding payload.

BuilderOps independent control-plane contract (#3790):
- BuilderOps does not inherit Product `API_KEY`, loopback bypass, or Companion proxy trust. Its
  independent service requires a bearer credential (or, when enabled, an admitted agent's SSO token) on health, status, metrics, record, and lease
  routes even when the caller is on the tailnet or loopback.
- The server-side credential manifest carries scope, revocation/rotation metadata, a non-secret
  SHA-256 verifier, bounded token length, and references only. Token length permits verifier-only
  substring scanning without retaining the bearer. Raw values may be supplied through host secret
  files for compatibility bootstrap but are never returned or stored in BuilderOps PostgreSQL.
- Complete durable request documents, including identifiers, envelope metadata, idempotency keys,
  and payloads, fail closed on registered bearer values, credential-shaped keys,
  credential-bearing database URLs, and known provider-token shapes. Secret references,
  fingerprints, scopes, credential IDs, and rotation generations remain valid durable metadata.
- Normal client, executor, probe, and operator scopes are separate. Authentication failure is
  `401`, insufficient scope is `403`, and a per-principal service limiter returns `429` without
  logging the bearer.
- The host outage probe uses distinct host-secret credentials for `health:read` readiness and
  `status:read` recovery-state inspection; the narrower health credential is never promoted to a
  broader scope merely to simplify the probe.
- Tailnet TLS is the transport boundary, not authentication. Live activation still requires an
  operator-provided separate BuilderOps engine on the configured control-plane host, real immutable
  pins, scoped host secrets, and the later BCP cutover gates. Deployment rejects active
  Funnel/public exposure before mutating Tailscale Serve, then configures HTTPS termination to the
  loopback-only API port and verifies the expected mapping; the repo configuration alone does not
  claim a running production service.
- Durable metadata allowlists are shape-checked: fingerprints must be SHA-256 values, secret
  references must identify a supported host-secret provider, and scope/rotation fields must have
  their bounded canonical forms. Credential IDs and verifier fingerprints are unique, and malformed
  manifest metadata fails closed before status is rendered. Credential-like spelling variants such
  as `APIKey` and credential-shaped values embedded in ordinary text remain denied.
- Candidate control-plane and PostgreSQL images are rebuildable operational state, not a backup or
  restore capability. Main CI emits and GitHub-attests one candidate-pair receipt binding the source
  SHA to both exact `linux/amd64` digests; deployment rejects independent digest arguments or an
  unattested/mismatched receipt. Verification enforces the certificate's `refs/heads/main` source ref
  and exact receipt source SHA. Backup/restore and recovery-egress tooling are deferred and are not
  candidate-attestation, deployment, readiness, or rollout gates. Only the push-only successor job
  receives OIDC/attestation permissions, never the pull-request image job.

Remaining gaps:
- ensure all externally exposed routers apply auth consistently
- ensure routes that require rate limits actually carry explicit limiter wiring
- choose long-term rate-limit storage posture for production (for example Redis-backed vs local-only)
<!-- SECTION:SECURITY:END -->
