---
status: Proposed
owner: Architecture / CES
date: 2026-12-29
---

# ADR-0072: Glamdring SSO identifies agents and the owner; Yggdrasil keeps deciding what they may do

## Status and authority

Proposed. The owner decided on 2026-12-29 that agents will use Glamdring SSO and that Yggdrasil should
be harmonized with it. Which surfaces adopt it, and how, is the proposal below and needs the owner's
acceptance. Acceptance authorizes source work (#7080, #7081) only. It does not authorize a live
client registration, a credential, a deployment, or public exposure of any service.

## Context

Glamdring is the owner's property and IT management system. Its sign-in service runs authentik,
privately, and is maintained outside this repository.

Yggdrasil surfaces identify callers in different ways today:

- **Product API** (`app/auth.py`): loopback and the Companion proxy are trusted. Other callers use one
  shared `X-API-Key`, and most client-facing routes have no authentication dependency. Agents cannot
  be told apart or revoked one at a time. The client contract names this gap as F2.
- **BuilderOps control plane** (`app/builderops/control_plane/auth.py`): a host-owned manifest already
  gives each agent its own bearer credential, with scopes, repositories, rotation and revocation.
  Some grants are reserved for a human principal.
- **Remote MCP** (ADR-0070): an embedded OAuth server for one client. The owner approves it on a
  tailnet-only page, identified by Tailscale.
- **Karakeep**: a local account on each instance.

### What authentik does

Checked on 2026-12-29 against the documentation and the 2026.11.1 source:

1. A service account exchanges its username and app password for a signed access token with the
   client credentials grant. The app password is still a stored secret; it expires after 360 days by
   default.
2. Sending the provider's own client secret instead signs the caller in as one generated account
   shared by everyone who holds that secret. That would erase per-agent identity.
3. The token audience is the provider's client ID. An administrator's claim mapping appears able to
   replace it with a fixed value (read in source, not tested). The authorization and token request
   code we inspected does not handle the RFC 8707 `resource` parameter, and token exchange rejects it.
4. Tokens can be introspected and revoked at the provider. A service that only checks the signature
   does not notice a revocation until the token expires.
5. "Agent accounts" are an Enterprise feature aimed at authentik's own API. Ordinary service
   accounts are enough here.

Bitwarden's machine-account documentation describes access tokens only. We found no documented way to
sign in to Secrets Manager with an external OIDC token.

## Decision

### 1. One rule for all surfaces

SSO answers **who is calling**. Yggdrasil keeps answering **what the caller may do**. A valid token
grants nothing by itself: the surface maps the identity to a principal it already knows, with scopes
Yggdrasil owns. Groups and roles in SSO never grant vault, write, merge or approval authority.

### 2. Surfaces

| Surface | Decision | Reason |
| --- | --- | --- |
| Product API, agent callers | **Adopt first** (#7080) | It has no per-agent identity today. SSO fills F2 without building another key system. |
| Karakeep, owner sign-in | **Adopt** (through #7081) | Supported by configuration in the pinned version. The same sign-in works on all three instances. |
| BuilderOps control plane | **Adopt after the Product API is proven** (through #7081) | It already has per-agent credentials, so the gain is one place to manage and revoke them. |
| Remote MCP | **Keep ADR-0070** | See section 6. |
| Companion UI and other local owner interfaces | **Keep** | Loopback and private-network access work without a second dependency. |
| Bitwarden access | **Keep machine accounts** | No documented OIDC sign-in. SSO does not control which agent can read secrets. |
| Model-access certificates, PostgreSQL, encryption keys | **Out of scope** | They are not user or agent sign-in. |

### 3. Agent identity

- Each agent has its own service account. Accounts are not shared between agents, and the shared
  provider client secret is never given to an agent. The generated shared account from finding 2 is
  refused.
- Each surface has one provider per channel. DEV, TEST and PROD therefore have different audiences,
  and a token for one is refused by the others. This holds even though stored secrets are shared
  between channels by the owner's decision (#7075).
- An agent's app password is its own credential, not a shared channel secret.
- Access tokens live at most 10 minutes. Agents get a new one with the client credentials grant; no
  refresh token is issued.
- Yggdrasil accepts only asymmetric signatures from the configured issuer. It checks issuer,
  audience, expiry and signature, and identifies the agent by issuer and stable subject, never by
  display name or e-mail address.
- An unknown but correctly signed identity is refused. The surface keeps the list of admitted agents.

### 4. Revocation

There are two controls. Disabling the account in SSO stops new tokens, so access ends within 10
minutes. Removing the agent from the surface's own list takes effect on the next request and works
when SSO is down. Signature checks are local, so requests do not depend on a call to SSO.

### 5. Outage and emergency access

- **SSO is down:** existing tokens work until they expire, using cached signing keys. After that, SSO
  agents are refused. An outage never widens access.
- **A presented token is always judged.** If it is invalid or cannot be checked, the request is
  refused. It does not fall back to the API key or loopback trust in the same request.
- **The owner is never locked out.** Loopback access, the API key and a BuilderOps manifest credential
  remain as emergency access. They are used by explicit choice, not automatically.
- **Karakeep** keeps local password sign-in until an SSO outage has been rehearsed on TEST. One local
  owner account always remains usable, so `DISABLE_PASSWORD_AUTH` stays off.
- **Repairing SSO must not require SSO.** Yggdrasil's deployment and secret tools do not sign in
  through it.
- A standby SSO instance helps only if it serves the same issuer and signing keys. Confirming this is a
  precondition for enabling SSO on PROD, and belongs to the Glamdring project.

### 6. Remote MCP and ADR-0070

This record **does not supersede** ADR-0070, including its identity section. That record rejected an
external provider partly because it would add a dependency for one owner. The owner now runs one, so
that argument is weaker, but two others remain:

- Claude calls the token endpoint from Anthropic's cloud. Using Glamdring SSO as the authorization
  server would require exposing the private sign-in service to the internet.
- ADR-0070 requires tokens whose audience is the MCP server's canonical URL, and refusal of a request
  for any other resource. authentik does not bind a token to the requested resource. A fixed audience
  set by claim mapping might satisfy the first part, but not the second, and is untested.

The owner's approval step already works without a password, so moving only that step to SSO would add a
dependency for little gain. Reopen this if authentik supports resource-bound audiences, or if more
than one person needs access.

### 7. Rollout and rollback

Each surface has its own setting, off by default; without it, behaviour is unchanged. Order: Product
API on DEV, then TEST; Karakeep; BuilderOps. PROD needs the owner's go-ahead for each surface.
Rollback is turning the setting off. The existing sign-in method stays in place, so no data is
migrated or lost. Removing an old method is a separate later decision.

Hostnames, issuer addresses and client secrets are host configuration and stay out of this repository.

## Alternatives

| Alternative | Why not |
| --- | --- |
| Per-agent API keys in Yggdrasil | Simplest for F2 alone, with no external dependency. It adds another set of keys to manage, against the owner's direction to use one SSO. It is the fallback if SSO proves unreliable. |
| SSO on every surface | Exposes the private sign-in service for remote MCP and makes local use depend on it. |
| Check every token with SSO on each request | Revocation is immediate, but every request then depends on SSO. Short tokens plus a local list give most of the benefit. |
| Authority from SSO groups | Moves write and approval decisions outside Yggdrasil's governance. |
| No SSO | Keeps separate sign-ins and leaves agents on the Product API indistinguishable. |

## Consequences

- Agents get separate, revocable identities on the Product API, and receipts can name them.
- Identity alone does not close F2. Client-facing routes without an authentication dependency stay open
  on the private network until enforcement is added to them. #7080 must list the routes it covers.
- An agent on the same host can still use loopback trust by not sending a token. Ending that is a
  separate decision.
- Yggdrasil gains a dependency on a service in another project. It is limited to agent access and one
  optional sign-in button.
- On acceptance, `docs/SECURITY.md`, `docs/SECURITY_TRUST_BOUNDARIES.md` and the client contract are
  updated by the task that delivers each surface.

## References

- [ADR-0070](ADR-0070-remote-mcp-client-profile.md) and
  [`MIMER_CLIENT_CONTRACT.md`](../contracts/MIMER_CLIENT_CONTRACT.md) (F2)
- Issues #7079 (parent), #7074 (this decision), #7080, #7081, #7075
- [authentik: machine-to-machine authentication](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/machine_to_machine/),
  [token exchange](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/token_exchange/),
  [service accounts](https://docs.goauthentik.io/users-sources/user/account-types/service-accounts/)
- [MCP authorization specification, 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
- [Bitwarden access tokens](https://bitwarden.com/help/access-tokens/)
- [Karakeep environment variables](https://docs.karakeep.app/configuration/environment-variables)
