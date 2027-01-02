State: Accepted owner-directed target-state boundary (2026-09-12); no separately deployed control-plane implementation is claimed.
Doc role: Heimdal external-systems ownership contract
Authority: Owns the ecosystem-level operational ownership boundary for external helper systems. Product meaning, security policy, Builder delivery authority, and the semantics of Heimdal's observation stream remain with their existing owner documents.
Owner: Heimdal / Yggdrasil ecosystem operations
Temporal class: strategic
Review cadence: event-driven, when an external system, credential boundary, or operational channel changes
Source of truth: this contract for ownership; the owner-authorized Builder Vault record surface for concrete helper-system records and runbooks once enacted; provider systems for provider-side state
Last reviewed: 2026-09-12

# Heimdal External Systems Control Plane

## Decision

Heimdal is the single Yggdrasil owner for external helper systems that support ecosystem and
Product/Runtime operations, and for their operational relationships. This includes external
accounts, channels, webhooks, service identities, credential references, integration lifecycle,
health/alert routes, runbooks, replacement, and retirement. External dependencies intrinsic to the
Builder System's build, test, PR, CI, model/tool, GitHub, or BuilderOps delivery authority remain
Builder-owned; they are not silently reclassified as Heimdal helpers.

This is an **operational ownership** boundary. It does not make Heimdal the semantic authority for
Product/Runtime data, Builder delivery state, security policy, or the meaning of an observation.
Heimdal's existing sensor responsibility remains valid: its observation path publishes attributed
events; the external-systems control plane manages the machinery used to operate the ecosystem.

Heimdal may itself be attached as a helper capability to another Yggdrasil surface. That does not
create a second owner or a new authority path. A minimal independent liveness check may observe
Heimdal so that the owner is not the only witness of its own failure.

## Ownership map

| Concern | Owner | Boundary |
| --- | --- | --- |
| External helper-system registry, lifecycle, identity, channel topology, runbooks, and operational status | Heimdal | One canonical operational registry; no personal or subsystem-owned duplicate |
| Host, VM, Docker, Proxmox, channel execution, and recovery mechanics | Yggdrasil Platform and Operations System | Executes already-authorized operations; does not become the helper-system authority |
| Mimer-facing webhook, API, or MCP adapter implementation | Integration Fabric | Reusable transport/capability layer under the applicable Mimer-facing contract and Heimdal's ownership contract |
| Constituent-neutral helper transport, such as Heimdal-to-Discord liveness delivery | Heimdal with the appropriate shared transport seam | Does not acquire a Mimer dependency merely because the helper is external |
| Security policy, credential scope, exposure, and rotation rules | Security/deployment owner documents | Heimdal must comply with these rules; it does not silently weaken them |
| Source health and domain truth | The source system, such as BuilderOps, Product/Runtime, or Proxmox | Heimdal observes and routes the signal; it does not replace the source authority |
| Provider-side account state | The external provider, operated through a Heimdal-owned identity | Provider state is external; its local representation is recorded in Builder Vault |
| Human-facing operational record | Builder Vault | Intended single catalog and runbooks; authority begins only on an accepted authority-capable record surface |
| Builder delivery dependencies | Builder System | Owns the external connectors and credentials needed to build, verify, release, and govern repository changes; no duplicate Heimdal ownership is implied |

## Builder Vault operational record

Builder Vault is the single human-readable operational record intended for concrete external
helper-system records. The repository must not grow a second hand-maintained inventory of servers,
channels, webhook URLs, provider accounts, or credential values. This contract does not override the
current Builder Vault classification: Builder Vault working artifacts remain non-normative until an
authority-capable, owner-approved record surface is defined and accepted. The live provider remains
the authority for provider-side state until that enactment step completes.

Each Builder Vault record should answer, at minimum:

- stable `system_id` and provider;
- purpose, capability class, environment/channel scope, and current status;
- `owner_system: Heimdal` and the responsible Heimdal service identity;
- provider-side server/account/channel identifiers, excluding bearer values;
- host-appropriate credential reference (macOS Keychain service/account reference on Mac, or a
  Linux/Proxmox host-native secure-store reference on that host), never the secret;
- allowed operations and explicit authority limits;
- health/readiness endpoint, alert route, failure and degradation behavior;
- provisioning, rotation, recovery, replacement, and retirement runbooks;
- last verification time, evidence/receipt references, and known gaps.

The repository contains only the ownership contract, machine-readable schemas/validation where
needed, and pointers to the Builder Vault record. A generated or receipt-bound projection is a
mirror, not a second authority. Enactment must therefore identify the authority-capable Builder
Vault surface explicitly; it may not promote an ordinary working note by location or recency.

## Credential boundary

Heimdal owns the credential lifecycle, but secret material remains in the host's secure secret
store. For the Mac-hosted control path this is macOS Keychain under the existing
`yggdrasil.host-secrets` namespace. A Linux/Proxmox-hosted control path uses the deployment host's
approved native secure store. Builder Vault and the repository store only logical references, scope,
fingerprints where explicitly permitted, and rotation metadata.

No secret value may appear in Git, Builder Vault, ordinary configuration, Discord messages, logs,
issues, PRs, or receipts. Moving the control path between Mac and Linux/Proxmox changes the secure
store reference, not the exposure or authority boundary.

## Shared Discord alert capability

Discord is a downstream delivery provider for one shared Yggdrasil alert capability:

- default route: one private `yggdrasil-alerts` channel;
- delivery: one-way incoming webhook managed by Heimdal;
- message contract: source system, environment, severity, transition, timestamp, correlation ID,
  and a redacted remediation pointer;
- state semantics: one notification on a sustained outage transition and one recovery notification;
- no acknowledgement, deployment, health, or semantic authority is granted to Discord;
- channel splits, if ever required, are by severity/privacy/audience, not by subsystem ownership;
- an optional Discord MCP may assist administration, but it is never part of the critical alert path.

The shared webhook adapter identifies its client with Discord's documented `DiscordBot`
User-Agent format and the public repository URL/version. Discord may reject the default Python
User-Agent with Cloudflare error 1010; this header carries no credential or provider authority.

The adapter requests `wait=true` so Discord confirms message creation rather than using the
[unconfirmed default](https://docs.discord.com/developers/resources/webhook#execute-webhook).
It uses verified TLS, ignores ambient proxy settings, refuses redirects, and accepts only HTTP 200
with a bounded valid Message confirmation identifying the configured webhook and message/channel
IDs. Missing, malformed, oversized or mismatched confirmation is a redacted delivery failure;
the source probe retains its existing incident/retry state. Response bodies and credential URLs
are never logged. This transport confirmation grants no workflow authority and does not imply
exactly-once delivery across uncertain network outcomes. Source delivery does not update an
installed host package.

The channel, webhook, provider account, and host-native credential reference are not shipped by
this document. They require the bounded delivery work tracked by the observability Issues and a
redacted live drill receipt.

The bounded bob-1 BuilderOps host binding under #6347 is
`heimdal-builderops-alerts`. The existing administrator-host BWS controller resolves only the
existing `non-prod` / `shared/discord.webhook` identity and sends it to a fixed
receiver on bob-1. The existing systemd encrypted credential facility supplies
only the BuilderOps probe's private temporary runtime handoff. The
[cloud-secret owner procedure](../CLOUD_SECRET_PROVISIONING/README.md#bob-1-builderops-alert-handoff)
owns application, recovery and rotation. This admission creates no provider,
channel, BWS account, Product consumer grant, or separate secret store; Heimdal
retains the shared relationship and credential lifecycle. The separately authorized
#6347 component window has, as of 2026-10-26, qualified this dedicated bob-1 probe binding and
one controlled down/recovery delivery pair through the existing shared destination;
its [runtime receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/6347#issuecomment-6405523126) preserves the exact scope and failure/retry evidence.
Other consumers and complete-system acceptance retain their separate qualification gates.

## Integration and event boundary

External helper systems that cross a Mimer boundary use the applicable Integration Fabric contract.
Constituent-neutral helper paths, such as Heimdal's independent liveness delivery, may use a shared
transport seam without acquiring a Mimer dependency. In either case, adapters provide capability or
transport and must preserve provenance, timeout/failure visibility, replacement posture, and
authority separation. No adapter may create a second semantic source of truth or bypass the
event/receipt boundary for an effect that matters to Yggdrasil.

Heimdal's registry is an operational catalog in the owner-authorized Builder Vault record surface;
until that surface is accepted, the contract defines the intended shape but does not claim an
enacted runtime registry. It is not a runtime workflow store, task queue, product database, or
replacement for GitHub/BuilderOps delivery authority. Each external relationship has one owner
system: Heimdal for ecosystem helper operations, and Builder System for delivery dependencies.

## Acceptance and change rule

This boundary is considered enacted only when:

1. the owner contract and Builder Vault record shape are merged and indexed, and an
   authority-capable, owner-approved Builder Vault record surface is explicitly defined and
   accepted;
2. concrete helper-system records identify Heimdal as owner and contain no secret material;
3. the Discord alert adapter has a host-native credential reference appropriate to its execution
   host (macOS Keychain on Mac or an approved Linux/Proxmox secure store) and a redacted outage /
   recovery drill receipt; and
4. each host or VM integration names the Platform and Operations execution boundary separately.

Evidence for the shared Discord alert:

- The owner [accepted the operational catalog](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5506#issuecomment-6488533372)
  on 2026-10-29.
- A controlled outage and recovery [passed on DEV](https://github.com/RasmusTho/agentic-pkm-mvp/pull/6509#issuecomment-6572302498)
  on 2026-11-02.
- PROD sent a confirmed down alert and a confirmed recovery in normal operation on 2027-01-01; see
  [the runbook](../OPERATIONS.md#prod-probe-and-push-alert-scheduled-backstop). The owner retired the
  TEST drill on that basis on 2027-01-02 (#6493).

Changes to ownership, credential custody, provider exposure, or channel authority require an
architecture/owner decision before implementation. Routine provider configuration remains an
operational action under this contract.

## Related documents

- `docs/YGGDRASIL_PLATFORM_AND_OPERATIONS_SYSTEM/README.md`
- `docs/HEIMDAL/README.md`
- `docs/HEIMDAL/ECOSYSTEM_SOS_MODEL.md`
- `docs/INTEGRATION_FABRIC_CONTRACT.md`
- `docs/LOCAL_SECRET_PROVISIONING/README.md`
- `docs/OBSERVABILITY_STABILIZATION/SCHEDULED_PROBE_AND_PUSH_ALERT.md`
- `docs/SECURITY_ARCHITECTURE.md`
