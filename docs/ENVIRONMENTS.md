# Environments

State: SoT v5.5 baseline with explicit `dev` / `test` / `prod` environment model, control surfaces, and artifact separation (Issues #263, #266), with the local `test` environment documented as the canonical bootstrap and verification posture. Channel-level identity, per-channel DB isolation, promotion, and rollback are specified by the v6.0 release-channels capability at `docs/RELEASE_CHANNELS/README.md`; this document continues to own environment selection and path scoping only.
Doc role: Core SoT
Authority: Canonical environment contract for the current baseline and forward-line work; defines what `dev`, `test`, and `prod` mean, what must remain invariant, and what may vary. Architecture, operations, testing, status, and component docs should reference this document instead of restating environment policy. Release-channel semantics (channel identity, DB-per-channel, promotion, rollback) are owned by `docs/RELEASE_CHANNELS/README.md`.
Temporal class: operational
Review cadence: as environment/channel posture changes
Last reviewed: 2026-10-21 (infrastructure-status routing only; environment policy unchanged)
Current infrastructure observation reference: 2026-10-21, `yggdrasil-infra/CURRENT_STATUS.md`; earlier runtime/acceptance receipts retain their original scope and dates.
Last verified against: docs/RELEASE_CHANNELS/README.md, docs/DEV_TEST_PROD_STARTUP_REDESIGN/README.md, app/release_channels/promotion_receipt.py, docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md, docs/deployment/profiles/TARS_PROXMOX.md, config/platform/product_tars_channel_topology.v1.schema.json, app/ops/product_tars_channel_topology.py, docker-compose.full-host-vault.yml, scripts/lib/deploy_channel_compose.sh, docs/STATUS.md (§Cognitive Expansion — activation status), ops/promotions/2026-06-13-cc3ce65d.md; Builder Vault dated evidence `docs/handoffs/TARS_CHANNEL_ACCESS_MEMORY.md`, `docs/handoffs/TARS_CHANNEL_ACCESS_REPAIR_RECEIPT_2026-09-07.md`, and `docs/handoffs/TARS_DEV_WATCHER_UPGRADE_2026-09-07.md`; read-only live dev/test evidence in [MARR Issue #5618, 2026-10-03 addendum](https://github.com/RasmusTho/agentic-pkm-mvp/issues/5618#issuecomment-5973820903)

## Overview

This document defines the active environment model for the repo, specifies the control surfaces for runtime environment selection and artifact path scoping, and documents the cross-environment invariants that must hold.

The purpose of this document is to make environment boundaries explicit and ensure that supported environments maintain clear vault, store, and runtime boundaries when isolation is required.

Reading rule:
- Use this document when a change touches environment-specific behavior, storage boundaries, runtime topology, write safety, rollout posture, or local bootstrap expectations.
- Use `docs/ARCHITECTURE.md` for system structure, `docs/OPERATIONS.md` for operator procedure, `docs/TESTING.md` for verification layers, and `docs/STATUS.md` for current rollout posture.

## Current infrastructure status and environment ownership

The dated physical inventory is owned by [yggdrasil-infra — Current local infrastructure](https://github.com/RasmusTho/yggdrasil-infra/blob/main/CURRENT_STATUS.md).
It records observed Macs, TARS guest roles, Docker engines, network, storage and services, with
explicit gaps and a 2026-10-21 observation date. Builder Vault carries the sanitized operational
handoff and protected host-local evidence locator. Private addresses and data bindings are not
copied into this environment contract.

This document continues to own environment selection, path scoping and isolation. The
[TARS profile](deployment/profiles/TARS_PROXMOX.md) retains placement/qualification requirements;
[deployment](deployment/DEPLOYMENT_AND_ENVIRONMENTS.md) and
[release channels](RELEASE_CHANNELS/README.md) retain deployment, promotion and acceptance authority.
The observed status is descriptive and grants none of those operations.

The October 3 dev/test table and September prod summary formerly embedded here are dated history,
not the current inventory. Earlier single-call Model Access and staged deployment receipts retain
only the exact scope they proved. Current host liveness, Docker health or an installed executor
does not replace candidate-bound functional or promotion evidence.

The existing placement and access constraints remain: exact channel VM and Docker engine identities
are fresh `product_tars_channel_topology.v1` qualification inputs, not environment-selection values.
VM 102 (`bob-1`, guest/system `builder-system`) remains separate from Product channel placement.
Channel SSH evidence does not authorize VM-102 access, and no channel key is to be copied to Builder
System. Do not start VM 9000 or restore VM 103 without a new owner-authorized decision.

## Vault terminology

"Vault" is overloaded. The word names four distinct things in this system, each carrying its own invariants. Pinning them keeps statements like "no vault at initiation" unambiguous and prevents work from relaxing the wrong invariant (for example, accidentally making the *test* vault optional and breaking deterministic UAT). This section is the canonical definition; other docs should reference it instead of redefining "vault" locally. It pins the term per `docs/VAULT_OPTIONAL_RUNTIME/PIN_VAULT_DEFINITION.md`.

The four senses:

- **Content vault** — the directory of Markdown notes the user authors and owns (the Obsidian-style sense: the folder a human opens).
  - *Invariants*: this is the human-first surface; writes to its tracked notes remain deterministic and guarded by write-safety and idempotency rules (see §Cross-Environment Invariants). `prod` operates on the operator's real content vault; `dev` and `test` use intentionally separate non-production content vaults (see §Vaults and Human-Facing Files). The continuity set that recovery must preserve is the content vault's notes plus their companion notes.

- **Vault-settings** — the per-vault settings/config surface that lives *inside* a content vault at the single canonical root `<vault>/settings/` (see `app/config/locations.py` and `docs/SETTINGS.md`). Retired locations are one-release compatibility inputs only: reads warn loudly, canonical files shadow matching legacy files, and values are never merged. `docs/SETTINGS.md` owns the mechanism and resolution rules; this document owns the four vault senses and their environment invariants.
  - *Invariants*: settings and policy remain the control surface for runtime behavior; environment selection must not bypass policy, allowlists, or write guards. Vault-settings are scoped to a specific content vault, not global, and a content vault whose required settings are corrupt or missing is `invalid`/`uninitialized` rather than usable. Their presence/validity is what distinguishes a *selected and initialized* vault from a merely existing folder.

- **`VAULT_ROOT` runtime binding** — the env/runtime binding that points the running process at a content vault at boot (resolved by `resolve_vault_root` / `resolve_optional_vault_root` in `app/config/paths.py`).
  - *Invariants*: this binding is the boot-time *pointer*, not the data. **Neither resolver silently falls back to a CWD-relative `./vault` anymore** — the `_DEFAULT_VAULT` (`./vault`) fallback that caused the `provenance="fallback"` "notes won't render" footgun (#2476) is gone. The two resolvers differ only in **how they signal the no-vault state** on an **unset/unbound** `VAULT_ROOT`: `resolve_optional_vault_root()` returns `None` (an explicit no-vault state) — this is the resolver the no-vault-at-initiation path uses; `resolve_vault_root()` instead **raises `VaultRootNotBoundError`** (it requires a bound vault, so callers that cannot tolerate no-vault fail loud rather than guessing `./vault`). Both resolvers agree on the other cases: a **set-but-missing** `VAULT_ROOT` (path configured but absent) fails loud with `VaultRootMisconfiguredError` — missing data is an error, not a no-vault state — and a **bound, existing** root resolves to that path, environment-scoped when requested. Per-environment overrides (`VAULT_ROOT_DEV`, `VAULT_ROOT_TEST`) and a CLI override take precedence over the base binding.

- **Test vault** — the vault the local `test` bootstrap/UAT harness binds (set via `VAULT_ROOT_TEST` / `TEST_VAULT_ROOT`, else the repo-local `vault-test` scratch fallback; plain `VAULT_ROOT` is a runtime binding and is not used to select the test seed vault; see §Canonical Local Test Bootstrap).
  - *Invariants*: it is resettable and reproducible, not persistent — the `test` bootstrap resets and re-initializes it from a clean start, and repeatability matters more than durability. It must remain isolated from the `dev` and `prod` content vaults so deterministic UAT does not depend on live or leftover state. Making the *test* vault optional or non-deterministic would break the canonical verification path and is out of scope for any "vault optional" work.

**Which sense "no vault at initiation" refers to.** "No vault at initiation" refers specifically to the **`VAULT_ROOT` runtime-binding** sense: the process boots with `VAULT_ROOT` (and any env-scoped variant) **unset/unbound**, so `resolve_optional_vault_root` reports the explicit no-vault state. It does **not** mean the content vault was deleted, the vault-settings are absent, or the test vault is skipped:

- A **set-but-missing** content vault is a misconfiguration that fails loud (`VaultRootMisconfiguredError`), not a no-vault state.
- Vault-settings and the test vault are unaffected by the no-vault-at-initiation contract; only the runtime binding may legitimately be absent at boot.

<a id="instance-default-vault"></a>

### Instance default vault (shipped, MVR-02 / #3856)

A fourth binding-adjacent concept now exists alongside the four senses above, and it is
**not** a fifth sense of "vault" — it names *which registered binding this instance starts
on*, not what a vault is:

- **`default_vault_binding_id`** — an explicit, durable, nullable field on the versioned
  instance vault registry (`app/instance/vault_registry.py`), living on the MVR-01
  instance-state volume. It survives restart and pinned-image force-recreate and resolves
  identically in every enabled registry consumer (API, worker, watcher, Heimdal capture
  watcher).
- **It is distinct from `last_active_vault_ref`**, which stays interaction history, and from
  the **`VAULT_ROOT` runtime binding**, which stays a deployment bootstrap. Neither is
  promoted into the default at runtime. Conflating them is what made restarts
  nondeterministic and turned an invalid explicit selection into a silent read/write against
  the wrong vault.

**Selection precedence (shipped resolver, `app/instance/default_vault.py`).** One resolver
applies, in order: one-request override → retained session selection → instance default →
explicit legacy bootstrap adapter → no-vault. It reports which branch won, and reports a
compatibility `DEFAULT_VAULT_ID` win distinctly from a durable operator-set default so "an env var
resolved this" is never mistaken for "the instance is configured this way". An explicit
selection that is unknown, removed, or unauthorized **fails closed** — it never falls through
to last-active, another registry entry, the working directory, or `./vault`. No-vault remains
a valid result. MVR-05 owns the HTTP carriers (`X-Active-Context-Override` and
`X-Active-Context-Session`); MVR-02 accepts their parsed values as distinct resolver inputs.

**How a default comes to exist.** Only through explicit producers, each provenance-tagged:

- `explicit_default_command` — the authenticated `GET`/`PUT`/`DELETE /api/instance/default-vault`
  route or the headless `python -m app.instance.runtime default-vault-get|-set|-clear`
  commands. Both go through one service, one locked registry transaction, and one redacted
  receipt, and neither ever writes `last_active_vault_ref`. **This is the only writer of the
  default.** Lifecycle, transfer, and mechanical instance-state commits carry it through unchanged
  and refuse a registration set that would orphan it, so no unrelated write can wipe a durable
  operator default or forge its provenance. A no-op set/clear is not a mutation: it burns no
  revision and publishes no event.
- `legacy_last_active_migration` — a **one-time** registry migration that preserves an existing
  picker-only install's restart journey by promoting a valid `last_active_vault_ref` to the
  default when no default exists. It lives in the legacy `design-handoff.app-local.v1` → registry
  schema migration and nowhere else, so the schema transition itself is the once-only guarantee.
  A registry already on the current schema is never given an inferred default, and every
  subsequent last-active change leaves the default untouched. A value carried over from a
  pre-MVR-02 image (an unlabelled `defaultVaultBindingId`) is untrusted: it is adopted only when it
  names exactly one current registration — under its own `legacy_unlabelled_adoption` provenance,
  because no operator command set it — and is otherwise preserved as `legacyDefaultVaultBindingId`
  lineage. It is never dropped, and never a reason to refuse to load an otherwise intact registry.
- `first_vault_initialize` / `first_open_existing` — the first-vault producers. On a registry
  that the locked transaction itself proves has no prior registration and no prior default,
  registration and default land in the same revision, exactly once. A later open, picker
  change, or last-active write never replaces it, and explicitly initializing a provisional
  read-only binding completes its identity without replacing the binding or the default.
  MVR-05B owns the authenticated request ingress that reaches this producer from the picker, so
  until that slice lands this producer has no production caller.
- `roll_forward_restored` — reserved for the scalar rollback lineage.

**Compatibility and bootstrap posture.** The env bootstrap adapter deliberately does **not**
create a default: `VAULT_ROOT` stays an explicit legacy bootstrap, not a hidden default. A
compatibility `DEFAULT_VAULT_ID` is an untrusted *logical* vault-ID lookup that resolves only
when that logical ID maps to exactly one local binding, and otherwise fails closed. Removing
the registration that is currently the default returns a conflict unless the same locked
transaction supplies either an explicit clear or one valid authorized replacement binding —
never a silently substituted or dangling default. Every mutation publishes exactly one
versioned `instance.default_vault.changed` event (see
[EVENTS.md](EVENTS.md#instancedefault_vaultchanged)) carrying the new registry revision and
no raw binding payload.

<a id="vault-init"></a>

### Vault initialization and the personal-vault-write constraint

**Vault initialization** is the act of writing the Design Handoff settings scaffold (`settings/vault.md`, `settings/local.md`, and companion files) into a folder so it becomes a fully *selected* (initialized) vault. Once initialized, the vault context resolves to `selected` and both reads and writes are enabled.

**Two distinct flows from the picker** must be distinguished:

1. **"Open existing vault"** — the human selects a pre-existing folder via `POST /api/companion/vault/select`. This is a *read-only selection*: the manager validates the folder and sets the in-process context (`selected` if already initialized, `uninitialized` if the folder exists but has no Design Handoff settings). **No scaffolding is written**, and an `uninitialized` folder — the personal-vault / not-yet-adopted case — is left entirely untouched: `validate_vault` returns before any write. (An *already-initialized* vault may have an absent `vaultId`/`localInstanceId` back-filled into its existing `settings/` during validation; that is identifier repair on a vault we already own — never new scaffolding, and never a write into an unadopted folder.) This preserves the contract: reads work on any existing folder (`uninitialized` is readable via `_READABLE_SELECTED_STATUSES`), but the human's personal vault files are never modified without an explicit, understood gesture.

2. **"Initialize new vault"** — the human explicitly chooses to create/init a folder via `POST /api/companion/vault/initialize`. This writes the Design Handoff settings scaffold into the chosen folder and then selects it. The choice is explicit and visible: the UI exposes the init form as a separate affordance (`data-intent="vault.initialize"`) distinct from the open/select affordance.

**Scaffolding placement decision (Option A, resolved #2312).** The settings scaffold is written *inside the vault folder* (`<vault>/settings/`), not in an app-local sidecar. Rationale: the Design Handoff settings are the vault's *identity manifest* — intended to be visible to the human, committable alongside vault notes, and shareable across machines via Git. They are not hidden system state. Writing them into the vault folder is the expected, correct behavior for a folder the human is deliberately initializing *as* a vault. Option B (app-local sidecar, vault folder untouched) was considered but rejected because it would decouple vault identity from the vault itself, breaking the committability/shareability requirement and creating split-brain risk if the sidecar is lost. Option C (hidden `.system/` dir) was considered but rejected: a hidden dir still writes into the human's folder and adds discovery friction without removing the write.

**Hard constraint preserved across both flows.** The hard constraint — "must not write into a human's personal vault without an explicit, understood choice" — is satisfied by flow separation, not by hiding files. The `select` endpoint writes no scaffolding and never writes into an `uninitialized` (unadopted) folder — at most it back-fills a missing identifier into an *already-initialized* vault's existing `settings/`; only the `initialize` endpoint writes the settings scaffold, and it is reached only through a deliberate human gesture ("Initialize"). The init form still lives in the vault-settings panel (`vault_settings_panel.py :: _action_forms`), which exposes it as `data-affordance-status="available"` only when the current status is `none`, `missing`, or `uninitialized`, making the affordance boundary visible. As of the recomposed no-vault front door (#2564, part of #2561), the **"Choose a vault" overlay no longer folds that init form (or any typed path field / machine-Role select) into the front door** — selection there is always a visual row click. The deliberate "Initialize here" gesture for an unadopted folder folds into the filesystem-browse confirm (Ask 3b / #2565); the typed-path init form is reached only through the vault-settings drawer (loaded-vault context), never the cold front-door picker.

**Non-empty target requires explicit confirmation (#2518).** "Deliberate" is hardened into "informed" when the chosen folder is **already populated**. An existing personal Obsidian vault (notes present, no `settings/`) resolves to `uninitialized`, so the picker offers Initialize for it too; initializing would add the scaffold *into the human's existing folder*. So `POST /api/companion/vault/initialize` refuses a non-empty target with **`409 vault_init_confirmation_required`** (and writes nothing) unless the request carries `confirm: true`. "Non-empty" means the folder holds any top-level entry other than ignorable OS noise (`.DS_Store`) — a brand-new/missing or empty folder initializes friction-free (preserves #2312 AC1). A `settings/` directory is **counted**, not assumed to be the Design Handoff scaffold: a human's own `settings/` folder must not be silently written into (so a `settings/`-only folder still requires confirm, and a fully-initialized vault avoids the gate by being `selected` rather than `uninitialized`). The Companion UI surfaces this as an **in-band confirm gesture** on the init form ("This folder already contains N item(s)…", then a "Confirm initialize" control that re-submits with `confirm: true`). This is a **single-actor, in-band proportional guard** — the human confirms their own write at the moment of an under-informed click — not a governance/agent approval loop (consistent with the UI control-action boundary, #2475). The guard sits at the picker-facing API boundary; manager-direct callers (`app/cli/vault.py`, `app/ops/test_channel_bootstrap.py`) are deliberate operator/automation actions and are not gated. `initialize_vault` itself stays idempotent (`write_missing` never overwrites), so a confirmed init into a populated folder adds `settings/` without touching existing notes.

**Read before write posture.** An `uninitialized` vault (existing folder with no Design Handoff settings) is readable but not writable. The `_active_companion_vault_root` gate uses `_READABLE_SELECTED_STATUSES = {"selected", "uninitialized"}` for read boundaries, so a human can browse notes before committing to initialization. Write boundaries pass `require_initialized=True`, which raises `VaultUninitializedError` and routes the write to the picker with reason `"uninitialized"` so the UI can surface the init affordance. This is the correct no-surprise behavior: reads always work on a selected folder; only writes require initialization.

<a id="nested-vault-boundary"></a>

### Nested vault boundary (a vault may contain privately-initiated sub-vaults)

With full-host filesystem access and in-process selection, a content vault may contain **other initialized vaults as subfolders** — a parent vault whose subtree includes child folders that are themselves vaults (their own `settings/vault.md`, possibly private). The boundary rule below keeps a parent's read surfaces from leaking a child vault's notes (#2313).

- **Vault-root marker.** A folder is a **vault root** iff `(<folder>/settings/vault.md)` exists — the same marker `validate_vault` keys on, building directly on the Option A scaffolding placement above. `app.vault.manager.is_vault_root(path)` is the cheap check: a single `stat`, no schema read, no healing.
- **Boundary rule.** Enumeration of a parent vault **stops at any nested vault root strictly below it**. The selected root is the floor and is never pruned; only deeper marked roots are boundaries. A pruned child subtree is treated as if it does not exist.
- **Child privacy (primary invariant).** A private child vault's contents must **never** surface through a parent vault's read surfaces. The parent acts as if the child subtree does not exist — this is a confidentiality boundary.
- **Owning-vault identity.** A note's owning vault is its **nearest enclosing vault root**, not the selected root if a deeper marker encloses it (`app.vault.manager.nearest_enclosing_vault_root`).
- **Navigation/UX.** Nested vault roots appear as **selectable boundaries (drill-in)** in the browser (`VaultBrowserStateResponse.nested_vault_roots`), never merged into the parent's note listing.
- **Cheap on large trees.** Detection prunes **during traversal** — the companion read surfaces enumerate via `os.walk` with in-place directory pruning (`_iter_vault_note_files`), so a nested child vault's subtree is never descended into (one `stat` per directory, no per-note ancestor rescan). This replaced the prior `rglob('*.md')` scans that ignored vault boundaries.
- **Scope.** The boundary is applied across the companion read/enumeration paths (`_select_vault_notes`, `_collect_vault_note_paths`, the vault browser, the vault-link-index, `/vault/notes`, the relation/Find surface, and the recents anchor) and the parent-identity ingest/index/watch/recall enumerators (index build, vault-alpha candidate selection, watcher scans, leave-point UUID lookup, filesystem search, and relevance note scans). Multi-vault binding (#2143) remains separate.

### Host mount source vs in-container binding (containerized runtime)

When the runtime runs in containers, the `VAULT_ROOT` runtime binding has **two process perspectives on the same content vault**. They must not be conflated (issue #2141); both still name one content vault, neither is a separate sense of "vault":

- **Host mount source** — the path on the Docker *host* that Compose bind-mounts in as the legacy `/app/vault` compatibility mount, sourced from `${VAULT_HOST_ROOT:?…}:/app/vault` in the explicit `docker-compose.legacy-vault.yml` overlay (#2386). It is carried by `VAULT_HOST_ROOT` (exported by `scripts/start_full_system.sh` and written into the generated `tmp/runtime.env` by `scripts/export_runtime_env.sh`) and must be a path that exists *on the host*. The required-variable form errors if `VAULT_HOST_ROOT` is unset — there is no `./vault` fallback.
- **In-container binding** — the path the running process reads via `resolve_vault_root()`. It is the fixed in-container mount target `/app/vault`, supplied to the container as `VAULT_ROOT` through the service `env_file:`. It must be a path that exists *inside the container*.

Writing the host path into the container's `VAULT_ROOT` is what made `resolve_vault_root()` raise `VaultRootMisconfiguredError` and the API 503 (#2141): the host path does not exist inside the container. The no-vault idle posture omits both `VAULT_HOST_ROOT` and the generated in-container `VAULT_ROOT`. `VAULT_HOST_ROOT` is a mount-machinery surface, not a vault-selection surface — it describes *where the one bound content vault is reached from* on the host, not *which* vault is active.

### Companion UI vault selection vs. watcher/worker ingest binding (#3119)

A **third** independent binding slot exists alongside the two above, and it is the one most likely to silently diverge from the human's expectation: the **watcher/worker's own boot-time binding**, governed by `WATCHER_VAULT_PATH` (`app/watcher/config.py`), not by `VAULT_ROOT` and not by the API process's in-process `VaultManager` selection.

The watcher is still a separately deployed daemon and `WATCHER_VAULT_PATH` is still its bootstrap adapter. The former #2476 posture ("document the split, do not converge") is superseded for the one compatibility lifecycle by SETTINGS-05C: the picker and watcher do not share the HTTP process's in-memory `VaultManager`, but they do converge through the protected, checksummed `settings_rebind.v1` transaction. Three inputs remain distinct:

- **API vault selection** — `VaultManager` in-process state (`app/vault/manager.py`), set by `POST /api/companion/vault/select` / `/vault/initialize`. This is what "vault selected through the Companion UI" means.
- **`VAULT_ROOT` runtime binding** — the API process's own env/boot pointer (§Vault terminology above), read by `resolve_vault_root()` / `resolve_optional_vault_root()`.
- **Watcher/worker ingest binding** — `WATCHER_VAULT_PATH` at boot, then the durable SETTINGS-05C candidate after prepare, old-root acknowledgement, commit, drain, and resume. The watcher changes its in-memory root only after the committed receipt; this is one compatibility lifecycle, not multi-active support.

**The pre-SETTINGS-05C gap.** A vault chosen or initialized entirely through the Companion UI picker (the primary new-user path, #3102) could set only the first slot. That was the #3119 failure: capture could write successfully while remaining invisible to ingest/embed/retrieval. The activated path now holds compatibility mutation ingress closed during the handoff and returns success only after the durable commit.

**Resolution: durable rebind plus visible phase truth.** The API writes the protected transaction; the separate watcher consumes it and reports its root through the heartbeat. `app.api.routes.ingest_binding.ingest_binding_status()` compares the heartbeat to the selected path and also exposes the rebind schema, phase, desired/applied revisions, lifecycle posture, and failure posture. It reports one of four binding states:

- `"bound"` — the watcher's fresh heartbeat confirms the same vault path.
- `"diverged"` — the watcher is alive but bound to a *different* vault.
- `"unbound"` — no heartbeat yet, or the last heartbeat is stale (watcher not confirmed running at all).
- `"unknown"` — no vault is selected yet, so there is nothing to compare against.

This status is surfaced on two paths: `GET /api/companion/workspace`'s `runtime.ingest` block (consumed by the Companion UI shell as an `workspace-ingest-unbound-banner`, independent of the existing vault-unreachable banner), and `POST /api/companion/capture`'s `ingest_warning` field (an advisory string alongside the `written` acknowledgement — the write itself is never gated or delayed by this check). Both degrade to a visible warning rather than raising, so a heartbeat-read failure cannot itself become a new outage.

The watcher may continue in its current process after a completed handoff, but only one compatibility root is active at a time. Generic multi-vault request/session selection and multi-active background lifecycle remain out of scope; MVR-06B owns the later supervisor handoff.

### Full-host access for in-process vault selection (#2310)

After Option-2 (#2309/#2325) the human selects any vault on any disk in-process, so the container must see the host filesystem. `api` / `worker` / `watcher` additionally bind-mount the host `/Users` and `/Volumes` at **identical container paths**, so a selected host-absolute vault path (internal SSD / iCloud Obsidian under `/Users/...`, or a `/Volumes/T7` external vault) resolves transparently in-container with **no path translation**. The mounts target the parents `/Users` / `/Volumes` (never a specific volume) so the stack boots when the T7 is unplugged. Activation requires Colima to share those host directories — see [`docs/ops/COLIMA_FULL_HOST_MOUNT.md`](ops/COLIMA_FULL_HOST_MOUNT.md).

**Write guardrail.** A broader mount widens what is *selectable / readable*, not what is *writable beyond the selected vault*. Vault writes go through `write_note_from_absolute`, which enforces `resolved_path.relative_to(vault_root)` (`app/knowledge/write_ops.py`), and `app/write_guard.py` gates vault writes; a write cannot escape the selected vault regardless of mount breadth.

**Legacy `/app/vault` mount (re-baselined, #2386).** The legacy `/app/vault` mount is **no longer in the base `docker-compose.yaml`**, and the base compose no longer carries the old `${VAULT_HOST_ROOT:-${VAULT_ROOT:-./vault}}` source — a no-vault idle startup (#2005) therefore cannot synthesize a repo-local `./vault` bind. The mount is retained only as an **explicit compatibility path** in the `docker-compose.legacy-vault.yml` overlay, which `scripts/start_full_system.sh` includes **only when a vault is explicitly bound** (`VAULT_HOST_ROOT` set). Pinned deploy/rollback narrows that compatibility further: a governed source already reachable through the base same-path `/Users` or `/Volumes` mounts uses `docker-compose.full-host-vault.yml` and does not bind the same tree again at `/app/vault`; sources outside those shared roots keep the legacy overlay. The legacy source uses the required-variable form `${VAULT_HOST_ROOT:?…}:/app/vault`, so Compose errors rather than falling back to `./vault` if no vault is configured. This compatibility mount exists for the remaining eager `resolve_vault_root()` consumers (Slices 05A–05C of #2311) that still require it; once those are fully migrated it can be dropped entirely. The additive `/Users` + `/Volumes` same-path mounts (#2310) are unaffected and stay in the base compose.

## Code vs Environment Separation

Two kinds of separation govern how `dev`, `test`, and `prod` stay isolated:

**Code separation** — which process runs which code:
- Each channel runs from a dedicated checkout or worktree (see `docs/RELEASE_CHANNELS/README.md §Channel model`).
- A `prod` process runs from a `stable`-pinned checkout; a `dev` process runs from a working branch. Separate worktrees prevent code churn in one checkout from affecting a running process in another.
- Code separation is the responsibility of the operator and the promotion workflow, not the runtime itself.

**Environment separation** — which data and config each process touches:
- The runtime resolves environment-specific vault roots, DB names, and runtime-artifact paths through `PKM_ENVIRONMENT` (see §Runtime Control Surface).
- `prod`: operator-configured prod vault, `app` DB, `tmp/` artifacts.
- `dev`: operator-configured dev vault, `app_dev` DB, `tmp-dev/` artifacts.
- `test`: operator-configured test vault, `app_test` DB, `tmp-test/` artifacts.
- Vault roots are operator-configured (`VAULT_ROOT` and the per-channel `VAULT_ROOT_DEV`/`VAULT_ROOT_TEST` overrides) — each channel binds one of the operator's own Obsidian vaults; the names are operator-owned, can change at any time, and are never hardcoded. The DB names and `tmp*` artifact dirs remain the fixed per-channel separators.
- Environment separation is enforced by configuration, not by code path differences.

**The two are orthogonal.** The environment selector controls *what data is touched*; the code ref controls *what code is running*. Both must be correct for a safe prod runtime.

**Current vs future invariants.** The separation requirements in §Separation Requirements describe the current baseline. Release-channel promotion contracts (how the `stable` ref moves, how migrations apply) are owned by `docs/RELEASE_CHANNELS/README.md` and are being hardened incrementally. The current priority is establishing a sound prod baseline; full promotion-workflow automation is a later hardening step.

## Deployment

**Source of truth: [`docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`](deployment/DEPLOYMENT_AND_ENVIRONMENTS.md).** That document is canonical for *how a deploy physically happens* — the build-once/promote model (CI builds a SHA-tagged image, each channel runs a pinned tag, promotion = tag bump + recreate), Companion UI gateways as managed units (retiring the ad-hoc `nohup` launch), the deploy/rollback/migration-gate/health-gate procedure, the live post-deploy UI smoke, and the auth↔topology (trusted-proxy `X-Forwarded-For`) decision. The current-reality vs target environment matrix (per-channel API ports, gateway ports, DB names, vault mounts, `.env.<env>` files) also lives there.

This document (`ENVIRONMENTS.md`) continues to own environment **selection** and **path scoping** — what data and config each channel touches (`PKM_ENVIRONMENT`, vault roots, DB names, `tmp*` artifact dirs). `docs/RELEASE_CHANNELS/README.md` continues to own channel **identity**, per-channel DB isolation, the promotion-plan contract, migration reversibility classification, and rollback semantics. For the complete Builder System / Dev System target on TARS VM `bob-1` (VM ID `102`), where guest/system `builder-system` runs, the deployment SoT and its TARS profile own placement and receipt-bound admission; this document does not claim VM residency or deployment. The deployment SoT implements the physical deploy beneath both and references them rather than restating them.

Reconciliation with #2527: #2527 ("prod runs dirty `main`, not `stable`") is the symptom-level reconciliation of the prod promotion ref and the dirty/diverged prod working tree. The deployment SoT is the systemic fix it pointed at — the shared bind-mounted-checkout model (which is *why* a "dirty prod tree" was possible at all) is replaced by pinned images. The promotion-ref decision recorded by #2527 is consumed by the deployment SoT and by `docs/RELEASE_CHANNELS/README.md`; it is not re-decided in either environments doc.

## Minimal Environment Model

The repo uses a lightweight but explicit environment model:

- `dev` = flexible local development environment
- `test` = isolated, resettable, reproducible verification environment
- `prod` = the active operator-facing runtime channel (the real vault), with bounded hardening still in progress

Interpretation rule:
- environment names describe operational posture, not different product semantics
- `test` is the first concrete reference environment for the current stabilization wave
- `prod` is a live channel today: a `stable`-pinned build runs against the real vault and is advanced through recorded promotion receipts under `ops/promotions/` (see `docs/RELEASE_CHANNELS/README.md §Promotion contract`). It is not a finished end-state — promotion-workflow automation and other operational details are still being hardened incrementally.
- **"Promoted to prod" is not "running in prod."** A capability whose code is on the `stable` ref is shipped to the prod *channel*, but that does not mean it is wired into a running service. Some capabilities are deliberately promoted **dormant** (code present, no runtime invocation); the channel being live is distinct from which capabilities are active. The authoritative live/seam/dormant breakdown is `docs/STATUS.md §Cognitive Expansion — activation status`.

## Environment Definitions

### `dev`
- **Purpose**: development, experimentation, debugging, local validation, and bounded forward-line exploration.
- **Isolation level**: flexible. Separate vaults and stores are strongly preferred, but the posture is optimized for iteration rather than strict reproducibility.
- **Vault/state/runtime boundaries**: may use local fixtures, dev-specific vault roots, selective resets, mock providers, and extra diagnostics.
- **Implemented now**: explicit runtime selection exists today through `PKM_ENVIRONMENT=dev` or `PKM_SETTINGS_PROFILE=lab`.
- **Not implied**: `dev` is not the canonical proof path for release readiness.

### `test`
- **Purpose**: isolated, resettable, reproducible local verification and UAT against a clean vault.
- **Isolation level**: explicit and strong. `test` must not depend on a live dev vault, hidden folder hints, or leftover runtime state.
- **Vault/state/runtime boundaries**: separate clean vault, resettable runtime artifacts, and a scripted bootstrap/UAT path that can be rerun from a clean start.
- **Implemented now**: `test` is a first-class `PKM_ENVIRONMENT` selector value alongside `dev` and `prod` (Issue #848 / PR #940). The runtime accepts `PKM_ENVIRONMENT=test`, scopes the database name to `app_test` (overridable via `PKM_DB_NAME_TEST`), scopes the vault root to a `-test` suffix (overridable via `VAULT_ROOT_TEST`), and scopes runtime artifact paths under `tmp-test/`. The repo-supported bootstrap path (`make test-bootstrap`, `make test-vault-init`, `uat-*`, and `scripts/start_full_system.sh`) remains the canonical local verification workflow on top of the selector.
- **Target contract**: this is the repo-supported local verification environment that should become self-contained end to end.

### `prod`
- **Purpose**: the operator-facing runtime used against a real vault and its associated runtime surfaces.
- **Isolation level**: conservative and safety-first.
- **Vault/state/runtime boundaries**: the real vault and its continuity artifacts must remain clearly separated from development and test surfaces.
- **Active channel today**: `prod` is the live operator channel, not a forward-only aspiration. A `stable`-pinned build runs against the real Midgård vault (`make prod-start-full`, with `VAULT_ROOT` loaded from `.env.prod.local`), with the operator-safe default posture, health/status surfaces, write-safety enforcement, and recorded promotion receipts under `ops/promotions/`. Channel identity, per-channel DB isolation, promotion, and rollback are owned by `docs/RELEASE_CHANNELS/README.md`, which treats `stable`/prod as operational; this document continues to own only environment selection and path scoping.
- **Promoted ≠ running** (do not over-claim): the prod *channel* being live does not mean every capability shipped to it is active. Code is promoted by moving the `stable` ref, but some capabilities ride along **dormant** — present on `stable` with no runtime invocation — by deliberate sequencing (for example, Wave 1 promoted Contextual Relevance Engine and durable-recall code inert; "CRE in prod" was not "CRE running", per `ops/promotions/2026-06-13-cc3ce65d.md §5`). Treat "promoted to prod" as a channel/code fact and consult `docs/STATUS.md §Cognitive Expansion — activation status` for which capabilities are actually live, seam, or dormant.
- **Still hardening (not a finished end-state)**: an active channel is not a completed operational story. Promotion-workflow automation (`prepare → execute → verify → rollback`), automated migration-reversal classification, and operator acknowledgement receipts are being hardened as a separate governance layer on top of the live baseline (`docs/RELEASE_CHANNELS/README.md §Future promotion hardening`). The current priority remains a sound, safe prod baseline.

## Cross-Environment Invariants

The following are SoT invariants and MUST remain true in `dev`, `test`, and `prod`:
- The same architecture contracts apply: vault-first human surface, companion/system surface, and rebuildable runtime surface.
- The event envelope and outbox semantics remain stable; DB outbox is canonical runtime queue semantics.
- Writes to tracked notes remain deterministic and guarded by write-safety and idempotency rules.
- Artifact identity, provenance, and receipt semantics do not change by environment.
- Settings and policy remain the control surface for runtime behavior; environment selection must not bypass policy, allowlists, or write guards.
- A real environment split must not redefine the human-facing contract in `docs/HUMAN-FLOWS.md`.

Environment is therefore an operational/runtime distinction, not a different ontology of artifacts or a different semantic model of the product.

## Allowed Variation by Environment

The following may vary between `dev`, `test`, and `prod` without breaking SoT, as long as the invariants above remain intact:
- runtime scale, process topology, and startup wrappers
- provider choice and model profile
- diagnostic verbosity, mocks, and test fixtures
- watcher cadence, tuning, and other explicit lab-only controls
- local fixture vaults, test stores, reset/reseed workflows, and scripted bootstrap wrappers
- operator gating and rollout posture for mutation-capable automation

**Variation rule**: environment-specific defaults may vary; environment-specific contract semantics may not.

## Separation Requirements

Environment separation MUST be explicit across the following surfaces.

### Vaults and Human-Facing Files
- `prod` must operate on the operator's real vault and its associated continuity artifacts.
- `dev` should use a separate fixture, test, or otherwise intentionally non-production vault when environment-specific experimentation or validation is being performed.
- `test` must use a separate vault dedicated to the repo-supported bootstrap/UAT path, distinct from the prod vault. The operator configures it via `VAULT_ROOT`/`VAULT_ROOT_TEST` (e.g. a dedicated test Obsidian vault); `make test-bootstrap` fails loud if no test vault is configured rather than fabricating one.
- `dev`, `test`, and `prod` must not implicitly share the same writable vault surface when the purpose is environment isolation.

**Implementation Status (Issues #266, #848)**:
- Vault paths are now environment-scoped via `app.config.paths.resolve_vault_root()`.
- Vault roots are operator-configured per channel — there are no synthetic `vault/`, `vault-dev/`, `vault-test/` defaults baked into the channel identity; each channel binds the operator's configured vault and fails loud when unset.
- Per-environment overrides honour `VAULT_ROOT_DEV` and `VAULT_ROOT_TEST`; the local bootstrap path also continues to honour `TEST_VAULT_ROOT` as the documented operator surface.
- Custom overrides via CLI flags bypass environment scoping.

### Stores and Persistence
- `prod` runtime persistence must be treated as production data even when it is rebuildable from the file-based continuity set.
- `dev` stores, indexes, and outbox state may be reset, rebuilt, or replaced for testing.
- `test` runtime state may be reset and rebuilt as part of the supported bootstrap contract; repeatability is more important than persistence.
- Rebuildable does not mean disposable in `prod`; recovery and audit expectations still apply.

**Implementation Status (Issues #266, #594, #848)**:
- Index outbox and store paths are now environment-scoped via `app.config.paths.resolve_runtime_artifact_path()`.
- Default behavior: `prod` uses `tmp/` subdirectories, `dev` uses `tmp-dev/` subdirectories, `test` uses `tmp-test/` subdirectories.
- Watcher settings automatically apply environment scoping to all artifact paths via `load_watcher_settings(environment=...)`.
- PostgreSQL now follows per-environment database naming conventions for runtime stacks:
  - `prod`: `app` (override: `PKM_DB_NAME_PROD`)
  - `dev`: `app_dev` (override: `PKM_DB_NAME_DEV`)
  - `test`: `app_test` (override: `PKM_DB_NAME_TEST`)
- PostgreSQL data uses separate channel-scoped Docker volumes:
  - `prod`: external volume `pkm-prod_pgdata`
  - `dev`: project-scoped volume `pkm-dev_pgdata-dev`
  - `test`: project-scoped volume `pkm-test_pgdata`
- Explicit `DATABASE_URL` / `DB_DSN` still overrides environment-derived conventions.
- File-based audit logs respect environment separation.

### Runtime State and Process Surfaces
- Watcher state, heartbeats, tick logs, incident logs, and similar runtime artifacts must be interpreted as environment-scoped operational surfaces.
- `dev` may expose extra diagnostics and lab-only controls.
- `test` may reuse the standard local runtime topology, but the repo-supported bootstrap path must reset runtime state before verification and must not rely on leftover watcher pause/state files.
- `prod` must keep these surfaces stable enough to support operator verification and incident triage.

**Implementation Status (Issues #266, #848)**:
- Watcher heartbeat, state files, and event logs are now environment-scoped.
- Default behavior: `prod` uses base artifact paths (`tmp/watcher_state.json`), `dev` uses `-dev` subdirectories (`tmp-dev/watcher_state.json`), `test` uses `-test` subdirectories (`tmp-test/watcher_state.json`).
- The local `test` Compose/bootstrap lane uses `tmp-test/runtime.env` so regenerated service env does not leak into the default `prod` runtime env file.
- Incidents and audit surfaces respect environment separation to prevent cross-environment contamination.
- The `test` bootstrap path resets runtime state explicitly before startup and verification.
- **Cross-container heartbeat visibility (#2991):** api/worker/watcher each resolve heartbeat/state paths to the identical absolute path (`/app/tmp/...` for `prod`/`dev`, `/app/tmp-test/...` for `test`), but each container previously did its own local `mkdir -p /app/tmp` — no filesystem was actually shared, so `/api/health` always saw its own container-local empty file and reported watcher/worker as not running even while they were alive. The base `docker-compose.yaml` now declares a `runtime-tmp` named volume mounted into api/worker/watcher at that shared path; Docker Compose namespaces named volumes per compose *project* (`pkm-dev`, `pkm-test`, `pkm-prod`), so each channel gets its own isolated volume instance automatically — no additional wiring needed for isolation.

### Settings and Policy Surfaces
- Environment selection must resolve through explicit settings/runtime configuration, not through undocumented convention.
- Lab/dev-only tuning must remain excluded from normal production runtime unless explicitly enabled by the documented control surface.
- The local `test` path is now selectable via `PKM_ENVIRONMENT=test` and gets scoped vault, DB, and artifact paths; the supported bootstrap contract (`make test-bootstrap`) continues to own resettable verification on top of that selector.

## Production Safety Expectations

`prod` carries the following additional expectations:
- safety beats convenience when the two conflict
- bounded writes only; no silent broad note mutation
- degraded or blocked mode is preferable to unsafe mutation
- health, status, and operator verification surfaces must remain meaningful
- rollout of mutation-capable automation must remain explicitly gated
- recovery paths must preserve the continuity set: vault notes plus companion notes

**Operational consequence**: production incidents, unsafe drift, or blocked write conditions should route through health/write-guard/operator workflows rather than ad hoc override behavior.

The STARTUP-03 compatibility surface is available as
`python -m app.release_channels.ordinary_boot doctor`. It resolves one exact prod
`ChannelManifest`, classifies required versus `degraded_ok` dependencies, and appends exactly one
terminal result for an operation id. The doctor has no build, pull, migration, pin, bootstrap,
provisioning, ingest, index, vault-restructure, activation, or writer-start hook. Its
`writers_permitted=true` result is read-only admission evidence for a separate caller; it is not a
deployment, promotion receipt, live-host acceptance receipt, or replacement for the current
canonical prod startup command.

The STARTUP-04 receipt surface is available as `python -m
app.release_channels.promotion_receipt`. Its promotion-test writer persists one signed,
content-addressed PASS/FAIL terminal receipt outside resettable test roots and consumes migration
classification through the existing release-channel reversibility module. It requires an
independently provisioned issuer trust root and never enrolls its caller's key. Candidate identity,
runner checks, and the complete baseline-to-candidate migration delta derived from immutable Git
objects are bound before signing. The v2 receipt signs the migration baseline, migration-set
identity, and canonical check-report identity; the writer and prod admission resolve the baseline
from the fixed canonical repository's authoritative current promotion ref (`refs/heads/main`,
exposed locally as `origin/main` in the current interim model), then compare all three against the
supplied report and context. Its prod command is a
pre-activation validator only: it rejects missing, stale, revoked, non-PASS, untrusted, or
identity-mismatched evidence and has no activation, deployment, migration, restart, or bypass hook.
Repository availability is not a live promotion-test or prod-activation receipt.

<a id="prod-ollama-topology"></a>

### Ollama topology (embedding identity; separate from Model Access)

The accepted Ollama-primary policy and dimension-matched Gemini fallback apply to embeddings, as
specified by [ADR-0023](adr/ADR-0023-embedding-egress-gemini-fallback.md) and
[`docs/EMBEDDINGS.md`](EMBEDDINGS.md). They do not make Ollama a prerequisite for the Product text
route or its provider-neutral `llm_access` health. The Model Access Router's accepted Ygg path is the
VLAN mTLS connection to the loopback-bound Mac mini Codex CLI executor; Tailscale is not a prerequisite
for that route. The Mac mini is not reserved exclusively for Ollama.

This section does not assert that an Ollama service or endpoint is currently running or reachable. If
an embedding deployment selects a network Ollama endpoint, its exact endpoint, authentication, and
private network path require separate host-side qualification; do not infer a Tailscale dependency
from this document. Local Compose overlays retain an Ollama sidecar for development/testing, but that
does not prove a remote service or model inventory is available. Never change embedding provider/model/
dimension identity or start a rebuild/download as part of a transport-only runtime repair.

#### Sidecar image version and restore

DEV, TEST and PROD inherit one Ollama sidecar image from `docker-compose.yaml`, pinned by release and
multi-platform index digest. The pin selects only this container. It says nothing about the separately
installed Ollama on the Mac portal (#5819), nor about what a running channel uses (#5326).

| Release | Index digest | Qualified |
| --- | --- | --- |
| `0.40.26` | `sha256:668c3d617fb5909328accbb74eb435e2fde5573a6b8227636c6d90fa0abf52b5` | 2027-01-01, #7019 |

This is the first qualified release. Keep old rows when adding a release, since they are the restore
list. The earlier reference was the floating `latest` tag, and on 2027-01-01 the channels had each
resolved it to a different release. These served their channels but were not qualified by the proof:

| Channel | Release before the pin | Index digest |
| --- | --- | --- |
| DEV | `0.40.4` | `sha256:926d40fd6eeeebd346b5c358a63de2a10ec995371cd93dd22f1843200694b1a6` |
| TEST | `0.40.0` | `sha256:1bef639749741b375e9a1eb2c1346fb57ce52f5432de1f74846e44ccc18e1687` |
| PROD | `0.33.1` | `sha256:075246f72d4109385b4a01c3ac8e9cbd26a0bcb21cd7aa30edbccd24e1b3180c` |

- **Upgrade:** change the pin, then run the isolated proof against a disposable Docker daemon, never a
  channel's: `PKM_OLLAMA_IMAGE_PROOF=1 python -m pytest -q -rs -s tests/deploy/test_ollama_image.py`.
  It starts the pinned image with its own temporary volume, checks the server version and the health
  command, pulls the embedding model there, and requires one finite vector of the declared dimension
  through the existing adapter. Without the variable that check is skipped, which is not evidence.
  Add a row with the result.
- **Identify what a channel runs:** `docker inspect --format '{{.Config.Image}}'` on its Ollama container.
- **Restore:** put an earlier row's release and digest back in `docker-compose.yaml` and deploy normally.
  Only the image changes. The model cache is the channel's named `ollama` volume, so never remove
  volumes (`down --volumes`) as part of a restore. An older release may not read a cache written by a
  newer one; qualify it with the isolated proof first.
- The first deployment after a change downloads the image, several GB, before the sidecar starts.
  Unpacked it takes over 9 GB on amd64, so check free disk first. The automatic image cleanup covers only
  the application image: remove the previous Ollama image by hand once no container uses it.

## Runtime Control Surface

The runtime provides explicit environment selection through a documented control surface with a clear priority hierarchy for `dev`, `prod`, and `test`.
The local `test` bootstrap workflow runs on top of the `PKM_ENVIRONMENT=test` selector and remains the canonical resettable verification path.

### Environment Variables

| Variable | Values | Purpose | Default |
| --- | --- | --- | --- |
| `PKM_ENVIRONMENT` | `dev`, `prod`, `test` | **Explicit** first-class runtime environment selection. Takes priority over all other signals. | (not set) |
| `PKM_SETTINGS_PROFILE` | `operator`, `lab` | **Legacy** settings profile control. Maintained for backward compatibility. `lab` -> dev environment, `operator` -> prod environment. The legacy profile does not select `test`; use `PKM_ENVIRONMENT=test` for that. | `operator` |

### Resolution Hierarchy

Environment resolution follows this priority:

1. **Explicit environment selection via `PKM_ENVIRONMENT`** (if set to `dev`, `prod`, or `test`)
   - The canonical modern control surface for runtime environment selection
   - Takes priority over settings profile
   - Case-insensitive; whitespace is stripped

2. **Implicit environment from settings profile** (if `PKM_ENVIRONMENT` not set)
   - `PKM_SETTINGS_PROFILE=lab` -> `dev` environment
   - `PKM_SETTINGS_PROFILE=operator` -> `prod` environment (default)
   - This mapping allows existing operator/lab workflows to continue working without changes

3. **Default to prod** (if neither explicit nor implicit signals are present)
   - Preserves current production-facing baseline behavior
   - Ensures safe defaults when no environment configuration is present

### Backward Compatibility

The existing `PKM_SETTINGS_PROFILE` control mechanism continues to work without changes:

- Operator runbooks and scripts using `PKM_SETTINGS_PROFILE=operator` are mapped to the `prod` environment
- Dev/lab workflows using `PKM_SETTINGS_PROFILE=lab` are mapped to the `dev` environment
- **No existing behavior changes silently.** Operators see the same control semantics; they now route through the explicit environment model internally.

The settings profile is now understood as a **narrower control mechanism that lives beneath the environment model**, rather than the full environment specification. As the runtime evolves, new environment-specific behavior should be controlled via `PKM_ENVIRONMENT` rather than extending the settings profile approach. The legacy `PKM_SETTINGS_PROFILE` mechanism does not project to `test`; `test` is reachable only through the first-class `PKM_ENVIRONMENT=test` selector, which the local bootstrap workflow now uses.

### Background lifecycle supervision (shipped, MVR-06B / #3864)

Background watcher/worker/settings lifecycles no longer take their binding from the frozen
`VAULT_ROOT`/`WATCHER_VAULT_PATH` env snapshot once the MVR-06B handoff has run; the env stays
a bootstrap adapter only. Control surface:

| Surface | Purpose |
| --- | --- |
| `python -m app.instance.runtime background-supervisor-handoff --channel <c> --registry-path <r> --host-global-root <h> --quiescence-proof-path <p> [--legacy-bootstrap-root <root>]` | One-time, inside the proved stopped deployment window: retire the #3163 picker bridge and seat the singleton/explicit-empty supervisor atomically. Idempotent after success. KD-A42F26A9AD87 applies: drain the outbox or stop writers before the MVR-06 opt-in on DEV/TEST. |
| `GET/POST/DELETE /api/instance/background-bindings`, `background-binding-list|inspect|add|remove` | Governed singleton/explicit-empty intent (a second binding is `capability_not_ready` until `background-many-binding-activate` atomically enables its matching queue-dispatch contract, MVR-06D below). |
| `background-role-revoke --channel <c> --host-global-root <h>` | After the handoff a GOV revocation must drain affected lifecycles through the ownership fence → exclusive binding-lease order; the unfenced form is refused. |
| `python -m app.cli binding-remove --vault-binding-id <id> [--replacement-default-binding-id <id>]`, `python -m app.cli binding-reactivate --root <root>`, `python -m app.cli binding-lifecycle-recover` (each with `--channel`, `--registry-path`, `--host-global-root`, `--watcher-posture running|absent`, and `--watcher-state-dir` when running) | Production registration removal (draining reservation → drain → final scan → tombstone commit → post-commit drain → ownership release) and same-channel tombstone reactivation (content epoch advance, derived-state invalidation, full rescan re-emitted and settled through worker dispatch, rebuild receipt), each crash-recoverable from its journal. The MVR-01C scalar rollback target is refused before any reservation. Cross-channel rehome (`InstanceRegistryRuntime.rehome_removed`) is reactivation followed by the governed transfer. |

The supervisor (`app/instance/background_supervisor.py`) is ownership-checked: start/rebind
requires the active MVR-01 ledger lease for this exact channel, binding, and canonical root
fingerprint, so a binding leased in another release channel, pending, retired, or whose root
changed is refused (also after restart). It reconciles the durable registry revision and the
background-role auth epoch at start and on every effect; wake-up hints
(`instance.background_intent.changed`) only accelerate that. Every background effect holds the
shared per-binding effect lease from final validation through I/O and receipt: the outbox worker
resolves the durable binding through its process supervisor and revalidates inside the lease, and
an ordinary watcher cycle runs inside `supervisor.effect()` on the durable root, while its
bracketing rebind scans stay the journal-bound reconciler. Pending queue rows of a removed or
relocated binding stay undispatched and attributable; MVR-06D (below) revalidates or quarantines
them.

### Per-binding supervision and binding relocation (shipped dormant/activated, MVR-06C / #3865)

MVR-06C generalizes the supervisor into a zero/one/many-capable per-binding supervisor and
activates production relocation. **Until the MVR-06D activation below, many-binding supervision
is dormant, not active:** production
supervises only durable intent, which every producer (API, CLI, the registry's own snapshot
validator, and the supervisor record's binding capacity of 1) keeps at zero or one binding until
MVR-06D atomically enables many-binding enrollment/start together with its queue-dispatch
contract. Only an internal capability-gated test harness can construct a many-binding supervisor
over an explicit set; it never enrolls that set in durable intent or dispatches queued work.

| Surface | Purpose |
| --- | --- |
| `python -m app.instance.runtime binding-relocate --vault-binding-id <id> --destination <root>` (with `--channel`, `--registry-path`, `--host-global-root`, `--watcher-posture running\|absent`); `python -m app.cli binding-lifecycle-recover` resumes an interrupted relocation; also `InstanceRegistryRuntime.relocate` | Production relocation of one registration to a new root holding the **same** vault. Journal `binding-relocation.json`: identity validation (the target's vault marker must name the binding's `vault_id` and `local_instance_id`) → `relocating` reservation (seals new foreground/background shared effects on both roots) → ownership fence + exclusive binding lease drain (waits for every authorized effect) → identity re-proof and ledger root-locator move → one registry commit (new root, advanced `bindingRevision`, path-free `bindingLineage` `relocated` entry) → registry/ledger/background convergence proof. A different initialized vault, a missing/incomplete/ambiguous marker, another local clone, an uninitialized binding, a missing target, an overlap with another registered root, and the MVR-01C scalar rollback target are refused before any mutation; a pre-move refusal compensates to the source. A moved (renamed) directory or a copy both relocate. Governed-lineage relocation to a different clone identity is not activated. Receipts carry no host path. |

Consumer behaviour after a relocation: the next request on an existing session resolves a new
ActiveContextSet generation (the binding revision changed), its context/cache identity changes,
and a superseded snapshot can no longer name either root. Background lifecycles reconcile from
the durable binding revision into a new generation on the new root; the worker recompiles
vault-authored settings when its binding *or root* changes. A stale holder that captured the old
root is refused at the ownership fence. Each lifecycle reconciles, drains, and fails on its own
(one binding's revision, ownership, sealed state, or GOV verdict never rotates or fails another;
the background-role auth epoch and the intent revision are instance-wide), and a running
lifecycle whose root lost its ownership lease is reported `failed`. Cross-process binding state is
handed between background processes as a versioned, redacted `BackgroundContextHandoff`
projection that the receiver re-validates against its own durable resolution; it never shares an
in-memory generation or env snapshot. Queued rows link their consumer context to the immutable
producer context at dispatch (MVR-06D below). The
legacy carrier-free compatibility selection held by an already-running API process is not rebound
by a relocation: its compatibility writes fail `capability_not_ready` because the selected root no
longer matches the registered compatibility root, but its carrier-free reads keep the process
selection until the picker reselects (a residual of the transitional adapter, D13/D14).

### Many-binding background lifecycles and queued-work convergence (shipped, MVR-06D / #3866)

MVR-06D completes the zero/one/many background posture. Many-binding enrollment/start and its
matching queue-dispatch contract activate together, in one registry generation, and only after
MVR-05's classification receipt and current binding/authority checks pass:

| Surface | Purpose |
| --- | --- |
| `python -m app.instance.runtime background-many-binding-activate --channel <c> --registry-path <r> --host-global-root <h> --quiescence-proof-path <p>` | One-time, inside the proved stopped deployment window (the all-process fence): validate MVR-05's complete cutover receipt, the MVR-06D outbox claim schema (`alembic upgrade head`, revision `fa06d0c00001`), that no undelivered unscoped `legacy-compatibility-binding` row remains (drain it through the singleton worker first — KD-A42F26A9AD87), and that no queue-state field predates the floor; then commit registry schema v4 with `minimumRuntimeSchema=mvr-06d` and a counts-only classification receipt. Idempotent. Before activation every second enrollment stays `capability_not_ready`. |
| `GET/POST/DELETE /api/instance/background-bindings`, `background-binding-list|inspect|add|remove` | After activation `intent_mutations` is `many`: the explicit set is any deduplicated number of members (zero is durable idle). Adding a member starts its own lifecycle at generation 1; removing a running member drains it under the ownership fence → its exclusive effect lease before the commit. |
| `background-queue-list`, `background-queue-reissue --row-id <id> --vault-binding-id <id>`, `background-queue-drop --row-id <id> --reason <r>` | Governed quarantine administration: inspect (ids, topic, binding, reason — never a payload), reissue only to the row's **same** stable binding once it runs under current authority (id and legacy-key lineage preserved; any other binding is refused), or drop terminally. |

Runtime behaviour once `mvr-06d` is recorded:

- **Zero / one / many.** Every watcher and worker process supervises one immutable background
  `ActiveContextSet` lifecycle per enrolled binding. Zero members idle truthfully (the worker
  reports `no_vault`, the watcher performs no effect, and restart never re-enrolls a default);
  one member runs exactly as one per-binding lifecycle; with several, each binding is watched on
  its own lifecycle root with its own watcher state directory and cadences, and each dispatches
  only its own queued work. A failed member (unregistered, sealed, ownership lease lost, GOV
  denial, undrained) is reported failed and performs no effect; it never redirects to another
  binding, and the aggregate is `degraded`, never healthy. With several members no single
  binding's settings are compiled process-globally; each lifecycle resolves its own context
  settings.
- **Recoverable claims.** The worker no longer polls with a plain select: it claims one row per
  scope (`global` singleton, or exactly one binding) through an atomic `FOR UPDATE SKIP LOCKED`
  lease with a database-monotonic fencing token, persists `effect_pending` before the effect, runs
  the handler inside a token-checked store transaction that records the effect outcome, and then
  acknowledges. `WORKER_CLAIM_LEASE_SECONDS` (default 300) bounds a lease. Only handlers whose
  effect is atomic with that outcome are admitted (no-effect topics and the knowledge-acquisition
  consumer signals); every vault-file or derived-projection handler topic (ingest, panel scan,
  promotion, debrief, note move, embedding) has no post-effect reconciliation read yet, so its rows
  stay pending, are counted as `unadmitted_pending`, and degrade readiness instead of dispatching.
- **Queued-work convergence.** Before dispatch every vault-bound row is revalidated against the
  current stable binding, a complete envelope, and payload locators that must resolve under the
  binding's current root. A routine restart or generation rotation keeps valid rows and records a
  new consumer context linked to the immutable producer context. Rows of a removed binding,
  a binding no longer enrolled, a binding denied by GOV, or with an incompatible absolute/stale
  locator (for example after a relocation) are durably quarantined without dispatch or
  acknowledgement. A transient failure (sealed, ownership, role revocation, drain) blocks rows
  rather than quarantining them. MVR-05's unprovable rows stay quarantined.
- **Rollback.** Every MVR-06A–06C image refuses the v4 registry at its schema gate before any
  registry, principal, or vault access. Recovery uses an MVR-06D-compatible roll-forward or
  rollback image; nothing lowers or compensates the floor.

Still out of scope: admitting the vault-file/derived-projection handlers to many-binding dispatch
(they need production reconciliation reads), the channel-transfer and reactivation drains (they
settle source rows through the reconciler-admitted singleton drain), and the D13/D14 residual
adapters retired by MVR-07A.

## Canonical Local Test Bootstrap

The official local `test` golden path is:

```bash
make test-bootstrap
```

Default target vault:
- `TEST_VAULT_ROOT=$(pwd)/vault-test`

Expanded path:
1. reset runtime state
2. initialize a clean test vault
3. seed the UAT notes
4. start the local stack against that vault
5. verify health/status
6. run scripted UAT

Contract:
- resets runtime state
- bootstraps a clean test vault layout without undocumented folder env vars
- seeds the repo-supported UAT note pack
- starts the local stack against that vault
- verifies health/status
- runs the scripted UAT flow successfully

For detailed specification and step-by-step verification contract, see `docs/LOCAL_TEST_BOOTSTRAP/`.

Operator note:
- `make test-vault-init` is the narrow helper that prepares the clean test vault without starting the stack.
- `test` is the current golden path for local verification and stabilization work.
- `dev` remains the flexible development posture, and `prod` remains the conservative operator posture.

## Parallel Local Stacks

The repo supports parallel local Compose stacks for `dev`, `test`, and `prod` on one machine without host-port conflicts.

Commands:

```bash
make prod-up
make dev-up
make test-up
```

Port map:
- `prod`: Postgres `15432`, API `18000`
- `dev`: Postgres `15433`, API `18001`
- `test`: Postgres `15434`, API `18002`

Compose files:
- `docker-compose.yaml` (base + prod defaults)
- `docker-compose.dev.yml` (dev overrides)
- `docker-compose.test.yml` (test overrides)

Notes:
- `make start-test-system` and `make test-bootstrap` remain the canonical **local** `test` verification workflow (resettable UAT). `start-test-system` leaves `VAULT_ROOT` empty in a fresh checkout with no `vault-test/`, so the runtime boots the no-vault idle posture (#2005 — the in-app picker, no exit) instead of failing on a missing scratch vault. If the caller explicitly supplies `TEST_VAULT_ROOT` / `VAULT_ROOT_TEST`, or if `make test-vault-init` has already created the repo-local `vault-test/`, `start-test-system` binds that test vault; an explicit missing path still fails loud. `make test-bootstrap` and `make test-up` keep the repo-local `vault-test` fallback because they seed/start the test vault. The companion-UI launcher itself (`make test-ui`, via `companion_ui_startup.sh`) idles without a vault regardless. This is distinct from `make test-start-full VAULT_ROOT=<path>`, the canonical **promotion-verification** test startup, which deliberately requires an explicit vault — see the startup-command table in `docs/runbooks/RUNBOOK_STARTUP_FULL_SYSTEM.md`.
- The `test` compose override sets `PKM_ENVIRONMENT: test` (first-class as of Issue #848 / PR #940), gives the one-shot migration service the in-container `app_test` DSN, and binds runtime services to the existing mock provider. The universal test overlay remains vault-neutral for the no-vault idle/picker posture: it disables the watcher and clears `WATCHER_VAULT_PATH` as well as omitting `VAULT_ROOT` / `VAULT_ROOT_TEST` and the `/app/vault` mount. An explicit test-vault startup adds `docker-compose.legacy-vault.yml` followed by the TEST-only `docker-compose.test-vault.yml`: the first mounts the selected host vault and binds `VAULT_ROOT` / `VAULT_ROOT_TEST` to `/app/vault`; the second deterministically restores `WATCHER_ENABLE=1` and `WATCHER_VAULT_PATH=/app/vault` even when the parent shell carries conflicting values. Test-channel isolation comes from that matching scoped DB, explicit scoped vault (`vault-test/` or operator-selected `VAULT_ROOT_TEST`), scoped artifact paths (`tmp-test/`), and port separation.
- Full parallel isolation still depends on DB separation work tracked by Issue #594.

### Native source-identity database diagnostics

The opt-in `native-source-diagnostics` profile provides a bounded diagnostic
boundary for source-identity authority checks. The source observer remains in
an immutable, `--network none` container and mounts the selected source at the
same explicit container root used by the accepted runtime, so Product
`source_ref` comparisons preserve their canonical locator. It carries forward
only the closed non-database registry inputs (`WATCHER_SCOPE_GLOB`, settings
profile, system directory, and inbox directory) needed to reproduce the
canonical registry plan.

A separate `source-identity-db-witness` service has no source mounts, requires
PostgreSQL read-only mode, and returns only schema-closed aggregate counts. The
private request is size-bounded and synchronously bound to the exact channel,
revision, canonical body digest, source-version digest, immutable image, and
unchanged before/after source snapshot. The coordinator refuses on malformed
frames, topology drift, image mismatch, writable database state, timeout,
overproduction, count incoherence, or temporary-container ownership conflict.
This diagnostic does not mutate source, metadata, Product rows, controller
state, deployment state, TEST, or PROD.

## Relation to Current Health, Write Guard, and Settings Direction

### Health and Write Guard

The health contract and write guard remain independent of environment selection. All production safety invariants (deterministic health checks, write guard enforcement, event safety) apply in `dev`, `test`, and `prod`. Environment selection does not bypass safety constraints.

### Settings and Configuration

The environment model provides **one canonical control point for environment-specific behavior across the runtime**, replacing the earlier scattered approach where settings profiles and partial environment knobs controlled different aspects independently.

- **Before**: Operator/lab profiles controlled watcher tuning; other environment-specific features used ad-hoc env vars or configuration files.
- **After**: Environment selection (via `PKM_ENVIRONMENT`) is the canonical signal for `dev`, `prod`, and `test`. Settings profiles are mapped to it for compatibility (`lab` -> `dev`, `operator` -> `prod`); `test` is reachable only through the explicit selector. New environment-specific behavior should register against this model rather than add new scattered controls.

### Operability and Transparency

Operators can check the active environment and understand the configuration state:

- `python -m app.cli settings-explain` and `python -m app.cli status` surface the resolved runtime environment
- logs and diagnostics can report which runtime environment is active
- the test bootstrap path remains explicit in `make test-bootstrap`, `docs/OPERATIONS.md`, and `docs/TESTING.md`
- configuration compiler and settings validator understand environment-aware behavior

Delivery receipt:
- Issue #265 / PR #272 shipped environment-aware operator diagnostics across health, status, settings-explain, and incident-facing surfaces. Environment reporting is no longer pending future work in this document; remaining follow-through should focus on the bounded local `test` bootstrap contract and other explicit slices of the environment model.

## Implementation

### Runtime Contracts

Environment resolution is provided by `app.config.environment`:

```python
from app.config.environment import (
    active_environment,
    is_dev_environment,
    is_prod_environment,
    is_test_environment,
)

env = active_environment()

if is_dev_environment():
    pass
```

The resolution follows the documented hierarchy: explicit `PKM_ENVIRONMENT` (`dev`, `prod`, or `test`) > implicit from `PKM_SETTINGS_PROFILE` > default to `prod`.

### Integrations

Settings modules (watcher, agent, etc.) that need environment-specific behavior should:

1. Import and use `active_environment()` to check environment state.
2. Document which settings are dev-only or environment-specific.
3. Respect the same write-safety and health constraints in all environments.
4. Test behavior across all runtime-selected environments (`dev`, `prod`, `test`) and keep the bootstrap path explicit where it remains the canonical local verification flow.

The existing `app.settings.tiering` module continues to work and is now understood as implementing profile-based (operator/lab) access to the underlying environment model.

## Constraints and Out of Scope

- Environment selection does not redefine product semantics.
- Channel identity, promotion, rollback, and DB-per-channel semantics are owned by `docs/RELEASE_CHANNELS/README.md`, not this document. This document continues to own environment selection and path scoping only.
- Deployment mechanics (image build/promote, managed gateways, deploy/rollback/health-gate procedure, auth↔topology) are owned by `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`, not this document — see §Deployment. The target is single-host Docker Compose with pinned, CI-built images and a deploy script; a hosted/cloud PaaS remains out of scope. Local, single-user promotion between channels is owned by the release-channels capability.
- Health/status/operator diagnostics changes are independent of environment selection.
- Multi-user/multi-instance coordination remains orthogonal to environment selection.

## Suggested Validation

- confirm `python -m app.cli settings-explain` reports the resolved runtime environment coherently for `dev`, `prod`, and `test`
- confirm `make test-bootstrap` remains the documented local verification golden path for `test`
- confirm environment-specific runtime artifacts do not leak between `dev`, `test`, and `prod` postures
- confirm status/operations/testing docs all describe the same `dev` / `test` / `prod` model and the same bootstrap path
