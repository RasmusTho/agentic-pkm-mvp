---
status: Accepted
owner: Architecture / CES
date: 2026-12-30
---

# ADR-0072: Glamdring SSO identifies agents and the owner; Yggdrasil keeps deciding what they may do

## Status and authority

Accepted by the owner on 2026-12-30 ([decision receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/7074#issuecomment-8203287722),
[family requirement](https://github.com/RasmusTho/agentic-pkm-mvp/issues/7074#issuecomment-8203354894),
[no-lockout requirement](https://github.com/RasmusTho/agentic-pkm-mvp/issues/7074#issuecomment-8203376724),
[harmonize with the existing service](https://github.com/RasmusTho/agentic-pkm-mvp/issues/7074#issuecomment-8203451071)).

The owner decided on 2026-12-29 that agents will use Glamdring SSO and that Yggdrasil should
be harmonized with it. On 2026-12-30 the owner said they are very open to making the sign-in service
reachable from the internet, to simplify access and replace today's weak password handling. Which
surfaces adopt SSO, and how, is decided below. Acceptance authorizes source work (#7080, #7081) only. It
does not authorize a live client registration, a credential, a deployment, or public exposure of any
service.

## Context

Glamdring is the owner's property and IT management system. Its sign-in service runs authentik and is
maintained outside this repository. Today it is reachable only on the private network.

### What already exists

SSO is partly in use, and this decision builds on it. According to Glamdring's configuration and work log,
read on 2026-12-30:

- Family members have personal accounts, with separate groups for adults and children. They sign in with a
  passkey or a password they chose. One family member has no device of their own and uses a password on a
  borrowed one.
- Home automation, the audiobook library, a shared family start page and the infrastructure
  administration already use SSO. Local sign-in is kept beside it in each.
- One address works at home without the private-network client, and remotely with it. Issuer and
  passkeys are bound to that address.
- A standby instance uses a replicated copy of the same accounts and signing keys. Automatic failover
  and return were tested when the sign-in application stopped. If the whole primary host is lost,
  switching the database and address is still manual.

Agents, Yggdrasil's own surfaces and internet access are not connected yet.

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
6. Signing in with a password alone is possible until multi-factor sign-in is made mandatory. App
   passwords and API tokens bypass multi-factor sign-in.

Anthropic's connector documentation says Claude can use an authorization server on another host than the
MCP server, with OpenID Connect discovery, if that host is reachable from Anthropic's network.

Bitwarden's machine-account documentation describes access tokens only. We found no documented way to
sign in to Secrets Manager with an external OIDC token.

## Decision

### 1. One rule for all surfaces

SSO answers **who is calling**. Yggdrasil keeps answering **what the caller may do**. A valid token
grants nothing by itself: the surface maps the identity to a principal it already knows, with scopes
Yggdrasil owns. Groups and roles in SSO never grant vault, write, merge or approval authority.

### 2. Built for a family

People who sign in include children. Security must hold, but **ease for the children comes first when
two safe designs compete**. This is a family's system, not a company's.

- **Nothing to remember on their own device.** The normal way in is a passkey: face, fingerprint or the
  device's own code. No code from another app or CAPTCHA is needed.
- **No device of their own is fine.** At home, a self-chosen password keeps working, as it does today.
- **Rarely asked.** A child stays signed in on their own device. Shared devices use a separate profile for
  each person, or a short session.
- **One family sign-in.** Yggdrasil surfaces use the existing accounts and appear on the existing family
  start page. No second account or new address to learn.
- **A parent sets it up and fixes it.** A parent adds the child and enrols the device at home, with the
  personal QR card already in use. A lost or
  replaced device is solved by a parent in a few minutes, without e-mail or a recovery code from the
  child.
- **Limits come from what the account may do**, not from extra sign-in steps. A child's account has only
  the services it needs and no administration rights.
- **Plain words.** Sign-in and error pages are in Swedish, and say what to do next: usually "ask a parent".

A sign-in design is accepted only after the children who will use it have signed in on their own devices
without help.

### 3. Surfaces

| Surface | Decision | Reason |
| --- | --- | --- |
| Product API, agent callers | **Adopt first** (#7080) | It has no per-agent identity today. SSO fills F2 without building another key system. |
| Karakeep, owner sign-in | **Adopt** (through #7081) | Supported by configuration in the pinned version. The same sign-in works on all three instances. |
| BuilderOps control plane | **Adopt after the Product API is proven** (through #7081) | It already has per-agent credentials, so the gain is one place to manage and revoke them. |
| Remote MCP | **Adopt after a proven test** (through #7081) | It can replace the OAuth server we maintain ourselves. ADR-0070 applies until then; see section 7. |
| Companion UI and other local owner interfaces | **Keep** | Loopback and private-network access work without a second dependency. |
| Bitwarden access | **Keep machine accounts** | No documented OIDC sign-in. SSO does not control which agent can read secrets. |
| Model-access certificates, PostgreSQL, encryption keys | **Out of scope** | They are not user or agent sign-in. |

### 4. Agent identity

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
- Token times are checked with at most 60 seconds of tolerance. Hosts must have working time
  synchronization; earlier drift on the infrastructure has already disturbed sign-in.
- An unknown but correctly signed identity is refused. The surface keeps the list of admitted agents.

### 5. Revocation

There are two controls. Disabling the account in SSO stops new tokens, so access ends within 10
minutes. Removing the agent from the surface's own list takes effect on the next request and works
when SSO is down. Signature checks are local, so requests do not depend on a call to SSO.

### 6. No lockout: outage and emergency access

The family must never be locked out because something does not work. This is a hard condition for every
surface that adopts SSO:

- **There is always another way in.** From home, an adult can reach everything the family needs without
  SSO and without the internet. The local sign-ins kept today are that way in and stay. The method is written down where an adult can find it when systems are
  down, and does not depend on one person, phone or passkey.
- **The home itself never depends on SSO.** Door locks, lights, heating and alarms work when SSO is down.
  Glamdring owns this; Yggdrasil must not introduce such a dependency.
- **Tested before use, and again regularly.** With SSO turned off, and then with the internet turned off,
  an adult signs in through the other way and lets a child back in. The test is repeated at least every
  six months and after a major SSO change. A failed test stops further rollout.
- **Nothing old is removed first.** An existing sign-in is removed only after both SSO and the other way in
  have been shown to work, and with the owner's go-ahead.
- **An outage does not sign people out** of a session they already have on their own device, where the
  service allows it.

What this means in practice:

- **SSO is down:** existing tokens work until they expire, using cached signing keys. After that, SSO
  agents are refused. An outage never widens access.
- **A presented token is always judged.** If it is invalid or cannot be checked, the request is
  refused. It does not fall back to the API key or loopback trust in the same request.
- **The owner is never locked out.** Loopback access, the API key and a BuilderOps manifest credential
  remain as emergency access. They are used by explicit choice, not automatically.
- **Karakeep** keeps local sign-in as the other way in, so `DISABLE_PASSWORD_AUTH` stays off.
- **Repairing SSO must not require SSO.** Yggdrasil's deployment and secret tools do not sign in
  through it.
- **The existing standby covers a stopped sign-in application.** Losing the whole primary host still
  needs a manual switch. Until that is automatic or rehearsed, Yggdrasil treats it as an SSO outage and
  relies on the other way in.

### 7. Remote MCP and ADR-0070

The target is that Glamdring SSO becomes the authorization server for the Claude connector and the
embedded server is retired. **ADR-0070 stays in force until the switch is proven.** When it is, this
record supersedes only the parts of ADR-0070 section 3 on the co-located authorization server and the
owner's login step. The runtime grant, the separate ingress, the tool allowlist, vault binding,
logging and exposure gates are unchanged. Revoking the runtime grant on the host remains the
authoritative stop.

One rule changes. ADR-0070 requires the MCP server's URL as token audience and refusal of any other
`resource`. authentik does not bind tokens to the requested resource. Instead, the connector gets its own
provider, used for nothing else, in each channel, and the MCP server accepts only that audience. A
token for any other service is then refused, which is the protection the rule exists for.

A DEV test with the owner's real Claude connector must show all of the following before the switch:

- Discovery, sign-in, token exchange and refresh complete.
- Tokens from another provider, another channel or an ordinary agent are refused.
- Revoking the runtime grant stops the next request.
- authentik accepts the `resource` parameter Claude sends without failing.

If the test fails, the embedded server stays and nothing is lost.

### 8. Reaching the sign-in service from the internet

Exposing the service adds attack surface. The security gain comes from passkeys and from having one
place to block access, not from the exposure itself. The service therefore opens only when these
conditions, owned and verified by the Glamdring project, are met:

- **The address does not change.** The public name is the one already in use. A new name would invalidate
  every registered passkey and every connected service.
- **From the internet, a passkey is required**, with user verification. A password alone works only on the
  home and private networks, as today. The service must be able to tell these apart reliably, and refuses
  password-only sign-in when it cannot. On a borrowed computer away from home, a passkey on one's
  phone can be used instead of a password.
- Enrolment happens at home with a parent (section 2), never on the public address.
- **Only sign-in is public:** the login pages, discovery, keys and OAuth endpoints. The administration
  interface and management API stay on the private network.
- **No back doors for people:** personal accounts have no app passwords, and recovery is not possible with
  an e-mail link alone.
- **Administrators carry the extra burden, not the children.** Each administrator has at least two
  passkeys and an offline recovery method, so a parent can always help a child back in.
- **Agents** use long, generated credentials with an expiry date, limited to the services they need.
- Failed sign-ins are rate-limited and raise an alert to an administrator. A child is never locked out for
  long by someone else's failed attempts.
- Security updates are installed promptly.
- Sign-in to every service already connected is tested before and after opening, from outside, and with the
  public address turned off. Local sign-ins are left untouched.

Only the sign-in service becomes public. This decision does not expose the Product API, Karakeep,
BuilderOps or any other Yggdrasil surface. Agents and services on the private network can keep using it
if the public address is down, provided the issuer address resolves there too.

### 9. Rollout and rollback

Each surface has its own setting, off by default; without it, behaviour is unchanged. Order: Product
API on DEV, then TEST; Karakeep; BuilderOps. The remote MCP test can start as soon as section 8
is met. PROD needs the owner's go-ahead for each surface.
Rollback is turning the setting off. The existing sign-in method stays in place, so no data is
migrated or lost. Removing an old method is a separate later decision.

Hostnames, issuer addresses and client secrets are host configuration and stay out of this repository.

## Alternatives

| Alternative | Why not |
| --- | --- |
| Per-agent API keys in Yggdrasil | Simplest for F2 alone, with no external dependency. It adds another set of keys to manage, against the owner's direction to use one SSO. It is the fallback if SSO proves unreliable. |
| Keep the sign-in service private | Smaller attack surface, but Claude cannot use it, so the embedded OAuth server must stay. This remains the fallback. |
| SSO on every surface | Makes local owner access and repair depend on it. |
| Check every token with SSO on each request | Revocation is immediate, but every request then depends on SSO. Short tokens plus a local list give most of the benefit. |
| Authority from SSO groups | Moves write and approval decisions outside Yggdrasil's governance. |
| No SSO | Keeps separate sign-ins and leaves agents on the Product API indistinguishable. |

## Consequences

- Agents get separate, revocable identities on the Product API, and receipts can name them.
- Identity alone does not close F2. Client-facing routes without an authentication dependency stay open
  on the private network until enforcement is added to them. #7080 must list the routes it covers.
- An agent on the same host can still use loopback trust by not sending a token. Ending that is a
  separate decision.
- Yggdrasil gains a dependency on a service in another project: for agent access, Karakeep sign-in and,
  after the test, the remote connector.
- If the remote MCP test passes, the embedded OAuth server can be removed from this repository.
- On acceptance, `docs/SECURITY.md`, `docs/SECURITY_TRUST_BOUNDARIES.md` and the client contract are
  updated by the task that delivers each surface.

## References

- [ADR-0070](ADR-0070-remote-mcp-client-profile.md) and
  [`MIMER_CLIENT_CONTRACT.md`](../contracts/MIMER_CLIENT_CONTRACT.md) (F2)
- Issues #7079 (parent), #7074 (this decision), #7080, #7081, #7075
- [authentik: machine-to-machine authentication](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/machine_to_machine/),
  [token exchange](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/token_exchange/),
  [service accounts](https://docs.goauthentik.io/users-sources/user/account-types/service-accounts/)
- [authentik: hardening](https://docs.goauthentik.io/security/security-hardening/),
  [Claude connector authentication](https://claude.com/docs/connectors/building/authentication)
- [MCP authorization specification, 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
- [Bitwarden access tokens](https://bitwarden.com/help/access-tokens/)
- [Karakeep environment variables](https://docs.karakeep.app/configuration/environment-variables)
