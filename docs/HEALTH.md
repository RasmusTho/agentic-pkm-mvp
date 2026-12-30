State: SoT v5.5 Reality-MVP baseline locked. This document defines the health CLI behavior and runtime health contract.
# Health CLI & Contract

Fast way to verify local dependencies (`health`) and the runtime health contract snapshot that drives the worker write guard.

For top-level operational runbooks, use `docs/OPERATIONS.md`. For runtime telemetry interpretation beyond the health contract, use `docs/OBSERVABILITY.md`.

<!-- SECTION:HEALTH:BEGIN -->
## Dependency checks
```bash
python -m app.cli health --json
```
- Returns `{"ok": bool, "checks": {...}, "trace_id": "..."}`.
- Exit code `0` when all checks pass, otherwise `1`.
- Use `--trace-id TRACE123` to correlate with other logs.

| Key | Source | What is validated | Remediation |
| --- | --- | --- | --- |
| `ffmpeg` | `app/cli/health.py:20-28` | `shutil.which("ffmpeg")` | Install via a package manager (`brew install ffmpeg` or `apt`). |
| `yt_dlp` | `app/cli/health.py:30-36` | Module import | `pip install -r requirements.txt`. |
| `index_outbox` | `app/cli/health.py` | Existing `INDEX_OUTBOX_PATH` is a readable, writable regular file; missing paths are reported without creating them. | Start the producer/bootstrap path or fix permissions and adjust the env path. |
| `llm_access` | `app/cli/health.py` + `app/model_access/capability_health.py` | Required, no-inference health over logical capabilities required by active configured text routes. Only fresh `available` capability observations pass; degraded, unavailable, unknown, missing, malformed, and stale observations fail closed. `transport_observation` reports configured network-path reachability separately, including when a pre-completion path fallback was used. Skipped eval routes and embeddings are not probed; embedding identity stays separate under `embedding_index`. The public API omits provider, model, transport, endpoint, and selected-path identity from model-access health. | Inspect `checks.llm_access.capabilities`, `checks.llm_access.transport_observation`, and correlate `trace_id`. The local CLI retains route configuration under `checks.llm_router` for operator diagnosis. |
| `obsidian` | `app/cli/health.py` + `app/knowledge/health.py` | Obsidian CLI in `PATH` and installer compatibility (`>=1.12.4`) when knowledge policy selects the Obsidian CLI adapter; an explicit `fs_vault` primary reports this dependency as skipped | Install/update Obsidian installer and ensure `obsidian` command is available when the CLI adapter is active. |
| `companion_diagnostics` | `app/cli/health.py:586-635` + `app/services/companion_diagnostics.py` | Calls `companion_diagnostics_summary(vault_root)`; reports `duplicate_companion_count` (UUIDs present in both canonical `⚙️ System/companions/` and legacy `_system/companions/`). Optional check — does not affect the `ok` boolean; skipped when `vault_root` cannot be resolved. | Inspect `checks.companion_diagnostics.data.duplicate_companion_count` in the JSON output (`python -m app.cli health --json`). Non-zero counts indicate historical duplicates from a dual-write era; remove the legacy `_system/companions/<uuid>.md` files manually or wait for a future migration tool. |

`checks.llm_access` is an `/api/health` dependency signal only. It does not change `/readyz`, whose readiness contract remains based on store/Postgres readiness; embedding identity remains separate under `checks.embedding_index`.

An explicit DEV/TEST `fs_vault` primary with fallback disabled is a valid non-production posture. Health checks the selected filesystem adapter and does not probe the inactive Obsidian CLI; production defaults remain unchanged.

## Provider-neutral capability health

`checks.llm_access.capabilities` reports the logical requirements of active configured text routes.
Each capability has a status (`available`, `degraded`, `unavailable`, or `unknown`), freshness, and
a safe reason code. The baseline capability is `text_generation`; additional requirements such as
`structured_output`, `native_tools`, `system_prompt_channel`, and `deterministic_execution` are
included only when requested by route intent. If multiple active task routes require the same
capability, every observation must be fresh and available. An adapter maps its own diagnostics and
declared capabilities into this contract; absence of an unselected adapter does not affect health.
The route inventory carries the caller contract for schema-backed `decide`, `plan`, `tool`, and
registered extraction routes, so those workloads require `structured_output` even though health
never invokes inference. A typed remote preflight refusal for one capability is reported against
that capability; other capabilities remain `unknown` when preflight stopped before checking runtime
readiness.
Route descriptions preserve an omitted reasoning effort. Health does not invent an explicit
`low` request for a model without reasoning control; the Product facade applies its compatible
execution defaults. An explicit incompatible effort remains a refusal under the same model
capability validation used by completion.
The Product health route also fails closed for a configured transport that the Product completion
facade rejects; configuring credentials for a different transport does not make that route healthy.

`checks.llm_access.transport_observation` reports configured executor-path reachability separately
with status, freshness, and a safe reason code. A successful configured path fallback is reported
as `degraded` transport while required logical capabilities can remain `available`. The observation
contains no selected path profile, endpoint, host, provider, or model identity; when no configured
executor network path applies its status is `not_applicable`.

A typed executor-path outage reports the required capability as `unavailable`. If path failure is
unclassified, or the local preflight request is invalid, capability status is `unknown` because no
adapter capability result was received; transport health is independently reported as unknown.

The API does not wait for a selected-route preflight to finish. It starts or joins a bounded,
process-local background sample; identical route, capability-intent, and configuration generations
share one in-flight probe. Cold routes and pending routes without a still-fresh prior observation
remain `unknown`, so required health stays false.
The API starts refresh after 15 seconds, allows at most one active probe and 64 pending probes,
and prioritizes cold-route probes over cached refreshes. It passes a 30-second timeout to the Model
Access client. That is a per-operation transport timeout, not a wall-clock deadline for the full
preflight; active work remains capped at one probe until its operation returns.
Passive Companion UI health reads use `/api/health?model_access_sampling=cache`. This selector reads
the existing process-local observer cache without starting or queueing a sampler. An empty, missing,
malformed, or stale cache remains unknown or degraded, so required health fails closed. Ordinary
`/api/health` calls keep the default bounded background sampling, `/api/operator/health` remains an
explicit health probe, and the synchronous CLI keeps its existing behavior. The selector changes
sampling only; the sanitized projection and upstream connectivity result remain unchanged. The
periodic Companion UI `/healthz` liveness check keeps its active refresh in development, test, and
production, so the Compose healthcheck remains a cache producer in every gateway profile.
Server-rendered entry and operator health reads stay passive and use the cache selector. The
process-local observer serializes background route refreshes and queues the remaining bounded work,
leaving a portal slot available for an ordinary Product request.
The standalone host probe acquires its own observation: each iteration makes one ordinary
background `/api/health` request. If required health is false and a model capability is cold or
stale, it qualifies the result using only `model_access_sampling=cache` reads, at 0.5-second
intervals within a 45-second acquisition deadline and at most 90 cache reads. Each HTTP request
uses the remaining budget, capped at 10 seconds, across isolated reader startup, DNS, connection,
headers and both success/error body reads. The same interpreter loads the trusted probe source;
the URL travels only through a private bounded pipe, with no inherited environment or raw error
output. Request input is capped at 16 KiB and response body/IPC output at 1 MiB. On timeout, the
parent kills and confirms reaping the exact child within one additional second; unconfirmed
termination stops the probe before another request. No timer handler or persistent worker is added.
A result arriving at or after the acquisition deadline fails closed, and cache reads never enqueue
another preflight. Final API `required_ok` and the host worker-heartbeat check still govern
recovery; unavailable, malformed, stale or missing results cannot clear an incident. Text-capture
remains cache-only and explicitly unqualified.
The loop preserves nominal 60-second iteration starts by sleeping only the remaining interval.
This avoids adding a full interval after qualification: a legal sample can complete after the
first window and still be fresh on the next read. Source regressions cover 25/50/85/100-second
synthetic samples, a 9-second readiness delay under the 10-second HTTP bound and bounded HTTP latency without another producer.
The 30-second freshness rule is unchanged; slow HTTP, notification delivery or scheduling can
postpone the nominal cadence, so these source tests do not guarantee arbitrary latency or live
health. Installing the updated host probe and proving live recovery remain separate scoped work.
Changes to the selected route, executor policy, policy-referenced host environment values, or
referenced authentication files create a new configuration generation.
The API aggregates raw observations on every request using their completion time and the existing
30-second freshness limit. While a refresh is pending, a prior sample counts only until it expires;
a completed failure immediately replaces it. Background sampling also records local observations with their original timestamps so passive
reads can evaluate mixed local and remote routes without triggering probes. The synchronous CLI
shares a result only for equivalent routes, capabilities and configuration within the same report.
Its per-operation timeout uses
`HEALTH_PROBE_TIMEOUT` (default `5` seconds for `codex_cli_tailscale`, `2` seconds otherwise). A successful health sample does not authorize
inference: Product completion performs its own preflight.

The public `/api/health` projection omits named provider, model, transport, and endpoint details from
model-access checks. It also reduces route-router and provider-inventory diagnostics to neutral
summaries. Local CLI output retains those diagnostics under `checks.llm_router` and
`checks.llm_providers` for operator troubleshooting. The evaluator checks the exact selected route,
does not choose a model, authorize provider/model fallback, or perform inference. A configured
network-path fallback may be used during no-inference preflight while preserving the logical route
and capability intent.

Skipped eval routes and embedding routes do not contribute to this aggregate. Embedding identity and
index compatibility remain under `checks.embedding_index`; `/readyz` remains governed by
store/Postgres readiness. This implementation does not activate a Product route or change any
provider/model default. The bounded capability contract is specified by
`docs/MODEL_ACCESS_ROUTER/REPORT_CAPABILITY_HEALTH.md`.

## Health contract snapshot
```bash
python -m app.cli health status --json
```
- Emits the `HealthContract` snapshot (`environment`, `state`, `reason`, `outbox_recent_age_s`, `catch_up_progress`, etc.).
- `environment` reflects the resolved runtime environment (`dev` or `prod`); controlled by `PKM_ENVIRONMENT` env var or implicit from `PKM_SETTINGS_PROFILE` (see `docs/ENVIRONMENTS.md`).
- `catch_up_progress` reports how the worker interprets its active queue (DB outbox when `STORE_BACKEND=pg`), while the JSONL audit log (`INDEX_OUTBOX_PATH`) is used for lag/idle detection.
- The worker heartbeat file (`$WORKER_HEARTBEAT_PATH`) is the signal the Docker healthcheck verifies; the contract observes the latest heartbeat timestamp too.
- Health and status diagnostics resolve the configured outbox path without creating the missing file, parent directory, or lock sidecar; path creation remains a producer responsibility.

- `catch_up_progress` now leans on `outbox_recent_age_s`, which is computed from the newest timestamp in the JSONL log. `catch_up` therefore means the worker has not seen new events within the configured thresholds rather than being stuck on the oldest record. If the bounded tail is malformed or indeterminate, the age and progress fields are `null`/unknown rather than zero.
- When the newest outbox event age exceeds `outbox_degrade_oldest_age_s` for the configured sample count, the contract transitions to `degraded` with reason `outbox idle ...` and suggests running `events-doctor`.
- Runtime processing is driven by the DB outbox; `INDEX_OUTBOX_PATH` remains the append-only audit log. Clearing the JSONL file only affects audit/diagnostics and does not reset the DB queue.
- There is no `health explain` command in this release; use `python -m app.cli health status --json` (plus the health incident log) to understand why a state transition occurred.

Write policy consumes a snapshot through `HealthSnapshotProvider` in
`app/health_snapshot.py`. `app/write_guard.py` composes the production
`DEFAULT_CONTRACT.evaluate` with the independent write policy; callers can
still supply a snapshot function to `WriteGuard`. Evaluation errors propagate
before writes. Only the configured subset of `yggdrasil.scaffold`,
`vault.layout_ensure` and `product.source_backed_rebuild` bypasses evaluation,
so a new vault can be provisioned before health can be evaluated.

## Dead-letter signal

The contract snapshot surfaces the dead-letter queue state (KERNEL-12 / #2774, audit invariant I-E4) so a "quietly does nothing" pipeline stall is loud instead of invisible:

| Snapshot field | Meaning | Source |
| --- | --- | --- |
| `dead_lettered_count` | Number of `outbox.event.dead_lettered` audit records — outbox rows the worker dropped after exhausting its dispatch-attempt budget; `null` when the source cannot be read safely. | DB outbox (`topic = 'outbox.event.dead_lettered'`) when `STORE_BACKEND=pg`; otherwise the JSONL audit-log tail. |
| `oldest_undelivered_age_seconds` | Age of the oldest DB outbox row still pending delivery (`delivered_at is null`); `0.0` when the queue is empty and `null` when the source is unavailable. | DB outbox only. On the file/memory path this is always `0.0` when readable — the JSONL log is an audit sink with no delivery tracking. |
| `dead_letter_status` | `pass`, `warn`, or `unknown`; `warn` when either threshold below is breached and `unknown` when the source cannot be read safely. | Computed from the two fields against `HealthThresholds`. |

Thresholds (configurable in the vault `health.md` `thresholds:` block, same as the outbox-age thresholds; both keys are optional and default when absent):

| Threshold | Default | Breach condition |
| --- | --- | --- |
| `dead_lettered_warn` | `1` | `dead_lettered_count >= dead_lettered_warn` (any dead-letter is loud by default) |
| `oldest_undelivered_age_warn_s` | `600.0` | `oldest_undelivered_age_seconds > oldest_undelivered_age_warn_s` |

Posture — **alerting signal only, read-only, no auto-repair**:

- A breach sets `dead_letter_status: warn` and appends an inspection hint to `suggested_actions`, and the CLI dependency check (`python -m app.cli health --json`, key `checks.dead_letters`) reports `ok: false` with the same fields.
- The YouTube sync projection consumes `dead_letter_status` for this global audit signal: a historical `dead_lettered_count` with status `pass` does not add `dead_letters_present`; request-store dead letters remain their own queue signal.
- A malformed or indeterminate JSONL audit tail sets the dead-letter fields to `null` and `dead_letter_status: unknown`; it is never treated as an empty/pass result. Inspect the outbox with `python -m app.cli events-doctor --path $INDEX_OUTBOX_PATH`.
- A breach does **not** block vault writes: dead-letter breach is not in `WRITE_BLOCKED_STATES` (`writes_allowed` stays `true`). Dead-letters are downstream-processing failures; capture is the product and stays available while processing is repaired.
- `checks.dead_letters` is a non-required check: it never flips the aggregate `/api/health` `ok`/`required_ok` booleans, so a full dead-letter queue cannot restart containers.
- Re-driving or clearing dead-lettered rows is an explicit operator/agent action; no health surface mutates the outbox.

The optional `checks.youtube_sync` diagnostic preserves `status: paused` when sync gates are intentionally off. The CLI reports that paused-only state as informational (`ok: true`) only when authentication is connected and no other reason code is present; auth, offline, queue, quota, and source failures remain degraded.

## Store-resolution signal

The contract snapshot surfaces store-backend resolution health (#2843, follow-on to KERNEL-03 / #2765) so a misconfigured or unreachable store backend is loud on the health surface — not just at first store write:

| Snapshot field | Meaning | Source |
| --- | --- | --- |
| `store_resolution_status` | `ok` or `failed`. `failed` means the production store seam (`app.stores.resolve_store_backend()`) could not resolve a backend: an explicit but unsupported `STORE_BACKEND` value, a configured-but-unreachable Postgres DSN, or no backend configured at all (no `STORE_BACKEND` and no `DATABASE_URL`/`DB_DSN`). | `app.stores.resolve_store_backend()`, the same seam `get_object_store()` / `get_vector_index()` use. |
| `store_resolution_error` | Human-legible reason when `store_resolution_status` is `failed`; `null` otherwise. | The `RuntimeError` message raised by the store seam. |

Posture:

- A resolution failure forces `state: unhealthy` (the same short-circuit path as a live Postgres-down ping, #2598) — `writes_allowed` is `false` and `/readyz` returns `503`. This is intentionally loud: before this fix, `_count_objects()` swallowed the resolution error and reported `store_object_count: 0` with the state otherwise healthy, so a misconfigured backend (e.g. no `DATABASE_URL`/`STORE_BACKEND` at all) looked identical to a genuinely empty, healthy store.
- A **genuine** empty store (backend resolves successfully, zero objects/outbox events) still reports `store_resolution_status: ok` and `bootstrap_state: empty` — resolution success and store emptiness are tracked independently so an empty store is never misread as a failure.
- When a durable vault is selected on the Postgres Product path, `product_readiness` additionally verifies that every vault-alpha-eligible retained Markdown source has exactly one matching `store_objects` projection with the RSC-02 replay tuple (source identity, source-content generation, and recipe version) and matching canonical text. An empty or corrupt Product projection therefore keeps `/readyz` at 503 until a source-backed rebuild converges; only the named `product.source_backed_rebuild` admission bypasses the write guard for that reconstruction prerequisite, while ordinary writes remain guarded and a no-vault boot or explicit empty workspace retain their existing semantics.
- A narrower post-resolution store-access fault (backend resolved, but `count_objects()` itself later raises — e.g. a migration-owned table missing) does not force `unhealthy`; it reports `bootstrap_state: unknown` with the error in `bootstrap_reason` and adds a `python -m app.cli health --json` hint to `suggested_actions`, so it is still visibly distinct from both `empty` and `active` rather than silently counted as zero.
- No-vault/no-DB idle boot (#2005) is unaffected: the API process still starts and `/healthz` stays an unconditional `200` liveness probe regardless of store-resolution state — only the deeper `/readyz`/contract snapshot goes loud. Loud is not the same as fatal at boot.
- Three sibling sites (`_count_outbox_lines_db`, `_dead_letter_stats_db`, the DB-dependency-down check) previously re-derived "is this backend pg?" from `os.getenv("STORE_BACKEND")` directly, defaulting an unset value to `"memory"` — diverging from the store seam's unset -> DSN-resolution semantics and silently skipping the DB-down short-circuit when a DSN was configured but unreachable. All three now consume one shared `resolve_store_backend()` resolution per `evaluate()` call instead of re-deriving backend semantics locally.

## Span + logging
The command is wrapped with `@span("health.check")`, so health check runs are recorded in `docs/OBSERVABILITY.md`. Exceptions populate `extra.error`.

## CI behavior
- `.github/workflows/ci-smoke.yaml` runs the dependency check with `LLM_PROVIDER=mock`.
- Run `python -m app.cli health status --json` after manual ingestion to confirm `state` is `running` and that `catch_up_progress["processing_mode"]` is `idle` (or `replay` while the worker catches up).
## Health threshold env-var overrides (lab profile only)

The `HEALTH_THRESHOLDS_*` environment variables can override the threshold
values that are normally read from the vault settings file:

| Variable | Field | Type |
| --- | --- | --- |
| `HEALTH_THRESHOLDS_OUTBOX_DEGRADE_OLDEST_AGE_S` | `outbox_degrade_oldest_age_s` | `float` |
| `HEALTH_THRESHOLDS_OUTBOX_RECOVER_OLDEST_AGE_S` | `outbox_recover_oldest_age_s` | `float` |
| `HEALTH_THRESHOLDS_DEGRADE_SAMPLES` | `degrade_samples` | `int` |
| `HEALTH_THRESHOLDS_RECOVER_SAMPLES` | `recover_samples` | `int` |
| `HEALTH_THRESHOLDS_DEAD_LETTERED_WARN` | `dead_lettered_warn` | `int` |
| `HEALTH_THRESHOLDS_OLDEST_UNDELIVERED_AGE_WARN_S` | `oldest_undelivered_age_warn_s` | `float` |

**These overrides are only applied when `PKM_SETTINGS_PROFILE=lab`.**
In operator/prod profiles (the default) the variables are silently ignored,
so accidental environment state cannot alter production thresholds.

To use threshold overrides locally:

```bash
export PKM_SETTINGS_PROFILE=lab
export HEALTH_THRESHOLDS_OUTBOX_DEGRADE_OLDEST_AGE_S=5.0
python -m app.cli health status --json
```

An invalid value for any override (e.g. non-numeric string) causes the load to
fail with `status: "fail"` and the runtime falls back to built-in defaults.

## Authority Spine Diagnostic

The `/api/health` response includes an `authority_spine` key that surfaces a bounded operator-visible posture summary for the runtime governance spine.

**This is a diagnostic surface only — it does not grant or deny authority and must never be treated as a semantic authority source.**

Fields returned under `authority_spine`:

| Field | Possible values | Meaning |
| --- | --- | --- |
| `write_guard` | `active`, `blocked`, `unavailable` | Current WriteGuard posture. `active` means writes are permitted; `blocked` means the current health state (e.g. `safe_mode`, `unhealthy`) is blocking writes; `unavailable` means the WriteGuard snapshot could not be read. |
| `authority_non_upgrade` | `enforced` | Confirms that no health signal is permitted to upgrade operational authority — enforced as an invariant. |
| `provenance_required_for_mutations` | `yes` | Confirms that all mutation-capable paths require explicit provenance; this cannot be disabled. |
| `read_projection_isolation` | `active` | Confirms that read projections are isolated from write/mutation paths. |

All values are bounded status strings; no raw state, path, secret, token, or traceback is exposed. The sanitization gate in `_sanitize_health_value()` applies to `authority_spine` exactly as it does to every other health field.

The `write_guard` field reflects the current cached `HealthContract` state without evaluating the WriteGuard or running the full health contract diagnostics. It transitions to `blocked` whenever the runtime enters a `safe_mode` or `unhealthy` state (see `app/health_snapshot.py:WRITE_BLOCKED_STATES`).
## Runtime health

### Background lifecycle supervisor (shipped, MVR-06B / #3864)

`BackgroundLifecycleSupervisor.health()` (`app/instance/background_supervisor.py`) is the
truthful health projection of the singleton/explicit-empty background supervisor in each
watcher/worker/settings process. It reports one entry per supervised lifecycle with
`binding_id`, `generation`, `status`, `intent_revision`, `registry_revision`, `auth_epoch`,
`context_id`, `capability_digest`, and `failure` — never a host path or binding payload.

| `status` | Meaning |
| --- | --- |
| `running` | The durable singleton binding is registered, not sealed, owned by this channel's active ledger lease for its canonical root, and authorized by GOV under the current background-role auth epoch. |
| `idle` | Durable explicit-empty or compatibility no-vault intent. Healthy and truthful; the worker reports `no_vault` instead of polling. Never a silent fallback to the default. |
| `failed` | Loud failure with a bounded reason: binding unregistered, `draining_removal` or `reactivating` (sealed until its rebuild receipt), ownership lease missing/pending/foreign/changed, or authorization revoked/stale. A failed binding never masquerades as healthy and never redirects to another binding. |

A new durable intent revision, binding revision, or auth epoch rotates the lifecycle into the
next `generation` after draining in-flight shared effects; a drain that does not finish keeps the
lifecycle `failed` and is retried. A reactivated binding stays `failed` (degraded) until its rebuild
receipt clears the reservation. In a `failed` or `idle` cycle the watcher performs no vault effect
and the worker dispatches no vault-bound row.

Where it is visible today: watcher and worker log the projection when their startup preflight
starts the supervisor (`error` for `failed`), the worker heartbeat reports
`status=background_lifecycle_failed` while blocked, and `background-binding-list|inspect` report
durable intent. MVR-06B itself reported no `/api/health` field; MVR-06D (below) adds it.

### Per-binding gated health (shipped dormant, MVR-06C / #3865)

MVR-06C generalizes the projection per binding. `health()` now returns `supervisor:
mvr06c-per-binding`, the gate posture `many_binding` (`dormant` in every production process;
`internal_harness` only in the capability-gated test harness), `binding_capacity` (`1` in
production until MVR-06D), and one redacted entry per supervised lifecycle, each also carrying
its `binding_revision`. Truthfulness rules added by 06C:

| Case | Reported |
| --- | --- |
| Binding under production relocation (`relocating` reservation) | `failed` with `binding is relocating`; no effect on either root until the commit, then the next reconcile rotates into a new `generation` on the new root. |
| Running lifecycle whose root lost its ownership lease (moved, replaced, or relocated elsewhere) | Rotated to `failed` (`ownership lease`) on the next reconcile or effect, never left reported `running`. |
| Two supervised bindings (internal harness only) | Independent entries: one binding's revision change, ownership failure, or GOV denial rotates or fails only that entry; the other keeps its generation. The background-role auth epoch and intent revision are instance-wide. |

Before the MVR-06D activation no production process supervises or reports more than one
binding (see below).

### Zero/one/many background health and `/api/health` (shipped, MVR-06D / #3866)

After `background-many-binding-activate` records `minimumRuntimeSchema=mvr-06d`, `health()`
reports `supervisor: mvr06d-per-binding`, `many_binding: active`, `binding_capacity: null`
(unbounded explicit set), an aggregate `status`, and each lifecycle's bounded `failure_kind`
(`role`, `unregistered`, `sealed`, `ownership`, `authorization`, `drain`). Before activation the
06C values (`dormant`, capacity `1`) are unchanged.

`GET /api/health` now carries an informational `background_lifecycles` field once the MVR-06B
handoff has run (absent before it; it never changes `ok`/`required_ok`). It is a read-only
projection: the API re-resolves every enrolled binding from durable truth (no drain, lease, or
effect), so its `generation` values are a projection — each watcher/worker keeps its own
generations in its heartbeat. Fields: the supervisor projection above, `dispatch_contract`
(`singleton` before activation, `mvr06d-claims` after), `readiness`, and `queue` (`backend`
`absent` for a memory store; for PostgreSQL after activation, per-scope counts of `pending`,
`claimed`, `effect_pending`, `reconciliation_required`, and `quarantined` rows plus
`unadmitted_pending`). Only opaque binding ids, revisions, statuses, and counts are exposed —
never a host path or payload.

| Case | `status` / `readiness` |
| --- | --- |
| Zero enrolled bindings (explicit-empty) | `idle` / `idle` — durable, never a fallback to the default, survives restart. |
| One or more bindings, all running, clean queue | `healthy` / `healthy`. |
| Any failed member | `degraded` / `degraded`; the failed entry is reported with its `failure_kind`, the others keep running, and no work is redirected. |
| A quarantined row, an unadmitted handler row pending, or the queue unreadable | readiness `degraded` (a valid global row never degrades it). |
| An `effect_reconciliation_required` row | readiness `blocked`: an ambiguous post-crash effect outcome is neither replayed, acknowledged, dropped, nor quarantined until an operator reconciles it. |

The many-binding watcher heartbeat keys `watchers` by `<spec>@<binding_id>`, omits
`vault_path`, and reports `degraded` when any lifecycle failed; the worker heartbeat reports
`background_lifecycle_failed` when a member is failed and nothing was processed. Readiness is
reported only after MVR-05's classification receipt and current authority checks passed at
activation.

<!-- SECTION:HEALTH:END -->

## Outbox and dead-letter signals

Cross-reference for every outbox signal that touches dead-lettering: the always-on read/alert
signal above (`## Dead-letter signal`) plus the PROD deploy-time stop condition below (#3903).

### PROD deploy pending-retry preflight

`scripts/deploy_channel.sh deploy prod <sha>` runs a read-only preflight,
`scripts/prod_deploy_retry_preflight.py`, before the pin file is written or Compose is touched. It
inspects pending (`delivered_at is null`) DB outbox rows and blocks the deploy when any row is
already at a **terminal retry boundary** — a state where the row's very next processing pass
dead-letters it instead of retrying, with no further code change or failure needed to get there:

- **Worker-level transient retry counter** — the re-emitted event payload's `_worker_retry_count`
  (stamped by the prior cycle onto the retry row) has already reached
  `_MAX_TRANSIENT_RETRY_ATTEMPTS` (3, `app/workers/outbox_worker.py`); the next transient failure
  for that row dead-letters immediately instead of being re-queued (`_queue_transient_retry`).
- **Dispatch-attempt crash-loop counter** — the outbox row's own `attempts` column has already
  reached `_MAX_DISPATCH_ATTEMPTS − 1` (4 with the default budget of 5; the budget is overridable
  via `WORKER_MAX_DISPATCH_ATTEMPTS`, same variable the worker itself reads). The worker bumps
  `attempts` and then dead-letters+acks in the *same* consume cycle, so a row observed pending
  between cycles tops out at `max − 1` — and that *is* the terminal state: its next non-transient
  dispatch failure dead-letters it. (`attempts == max` is only observable in the milliseconds
  crash window between the bump and the ack.)

The preflight understands both live row shapes: envelope rows written by
`write_outbox_event` (counter nested at `payload->'payload'->'_worker_retry_count'`) and legacy
flat rows (counter at the top level) — mirroring the worker's own `_coerce_event_from_db`
unwrapping.

This is exactly the failure class that let #3124's promotion pass every existing gate (deploy,
health, exact-SHA, embedding, live smoke) while eight `panel.scan.requested` rows already at
retry-3 silently dead-lettered the moment the worker restarted — undetected until post-promotion
verification.

Posture:

- **Read-only.** The preflight never acks, replays, edits, or otherwise mutates an outbox row
  (KERNEL-12 invariant, same as `dead_letter_stats()`). It only decides whether the deploy may
  proceed.
- **Redacted.** The failure output reports aggregate counts only — `terminal_pending_count`, a
  `by_topic` breakdown keyed on the event-type label, and a `by_classification` breakdown by which
  counter is exhausted — never payload content, note/source paths, DSNs, or credentials. The DSN
  itself is resolved by asking `app.release_channels.channel_isolation_preflight` (the one
  purpose-built resolver for Compose's own precedence rule) what `docker-compose.prod.yml`'s
  `worker` service actually binds — **not** by reading `./tmp/runtime.env` or any other `env_file`
  layer directly. Compose's documented rule (`docker-compose.dev.yml`, `docs/RELEASE_CHANNELS/README.md`
  :: Compose/env binding invariant) is that a service's `environment:` block always wins over its
  `env_file:` chain for the same key, and the prod overlay sets `DATABASE_URL`/`DB_DSN` directly in
  `environment:` for every channel-critical service — so in the normal case (no shell override) the
  effective binding is the overlay's own interpolation default, regardless of what any `env_file`
  (governed runtime env file included) happens to contain. Nothing is exported to the wider shell,
  passed to Compose, or printed (the #3875 posture). Two interpolation sources are consulted, in
  Compose's own precedence order (ambient wins, `--env-file` still contributes when ambient does
  not set a key): the ambient shell environment, which behaves identically for the preflight and
  the real `docker compose` invocation since both read it from the same shell; and the channel pin
  file (`config/deploy/prod.env`), which the real deploy also passes to Compose as `--env-file`
  (`scripts/lib/deploy_channel_compose.sh`) — committed pin files carry only `APP_IMAGE_*` keys
  today, so this is normally a no-op, but an operator-added `DATABASE_URL`/`DB_DSN` there (nothing
  prevents it; `write_pin()` only strips `APP_IMAGE_*` on rewrite) is honored identically by both.
  In the normal case the resolved
  value names the Compose-internal `db` service, which the preflight (running on the host, not
  inside the Compose network) translates to the host-published port — `docker-compose.yaml`'s `db`
  service publishes container port 5432 on host port 15432 and the prod overlay does not override
  it; any other resolved host is left untouched.
- **Never silent.** The deploy log always carries exactly one status line —
  `prod pending-retry preflight: ok`, `... skipped:<reason>`, or
  `... blocked terminal_pending_count=<n>` — so a skipped safety gate can never masquerade as a
  pass.
- **PROD deploys only.** dev and test channel deploys are unaffected, and `rollback prod` is
  deliberately not gated: the prior stable ref must always be recoverable
  (`docs/RELEASE_CHANNELS/DEFINE_ROLLBACK_CONTRACT.md`).
- **Ordinary pending work is unaffected.** A row below both thresholds never blocks a deploy, no
  matter how large the pending queue is.
- **Fails open on infra unavailability.** No DSN configured, the DB unreachable, or the outbox
  query itself failing skips the check (visible `skipped:<reason>` line) rather than blocking the
  deploy — DB/API availability is a distinct, already-gated concern (health/version gates run
  later in the same script), not this check's job.

Operator action on a block: inspect the reported topic(s) — for example
`python -m app.cli events-doctor --path "$INDEX_OUTBOX_PATH"`, or the live outbox for the affected
topic — to find why processing keeps failing, resolve the underlying cause, then redeploy. The
preflight itself performs no remediation; clearing or replaying the affected rows remains an
explicit, separate operator/agent action, same as any other dead-letter recovery.

## False-green register

One authoritative place stating what each always-on health surface's **green** signal
actually means — and where green can lie. Operators must read this before trusting any
single green during go-live or an incident. Kept consistent with the code as of the
Observability Stabilization epic (#2597); the "fixed by" notes point at the slice that
closed each gap.

| Surface | Green means | Where green can mislead |
|---|---|---|
| `GET /healthz` (api) | the API process is alive and serving HTTP | **Unconditional by design** — returns `200 {"ok": true}` with *every* dependency down. It is a liveness probe, not a dependency signal; use `/readyz`. |
| `GET /readyz` (api) | the readiness contract is in a ready state **and** Postgres is reachable **and** the store backend resolves | Reflects real DB health since **OBSSTAB-01 (#2598)**: a live `ping_postgres()` runs inside `HealthContract.evaluate()`, so a DB outage forces `unhealthy` → `503`. Before #2598 it keyed only on outbox-event age, so a quiet-window outage still returned `200`. Also reflects store-resolution health since **#2843**: an unknown `STORE_BACKEND` value or no backend configured at all (no `STORE_BACKEND` and no `DATABASE_URL`/`DB_DSN`) now also forces `unhealthy` → `503`; before #2843, `_count_objects()` swallowed that resolution error into `store_object_count: 0` and the process reported ready. Note `degraded` is still a *ready* state (writes paused, reads served) — green here does not guarantee writes are accepted. |
| `GET /api/health` (api) | every **required** check passed and the runtime probes are healthy | A `false` here means a **required** check or a runtime probe failed — it is **not** caused by an optional tool: `_checks_ok()` only counts checks with `required=True` (`app/cli/health.py`), so an absent optional tool (e.g. `ffmpeg`, `companion_diagnostics`) does **not** flip the result. `ok` and `required_ok` are currently computed identically; the OBSSTAB-04 probe keys on `required_ok`. LLM health is the no-inference preflight of selected text routes (`checks.llm_access`) through the Product model-access facade; it does not inspect local provider credentials or require a local Ollama service. The API returns promptly and samples remote routes in a bounded background operation; cold or pending samples are unhealthy, and completed samples remain usable for at most 30 seconds. The 30-second Model Access client timeout applies per transport operation, not to total preflight wall-clock time; active work remains capped at one probe, with additional route refreshes queued. A failed refresh replaces the previous sample. The CLI uses `HEALTH_PROBE_TIMEOUT` (default `5` seconds for `codex_cli_tailscale`, `2` seconds otherwise), independent of generation/embedding `LLM_TIMEOUT`. Product completion still performs its own preflight. |
| `GET /agent/health` | the agent HTTP route is mounted and responding | **Known residual false-green:** returns `200 {"heartbeat": …}` regardless of whether the agent loop is actually alive (`app/api/routers/agent.py`). Do not treat it as agent liveness. Making it reflect real agent state is out of scope for Fas 0. |
| Container healthcheck (`docker ps` / compose status) | the worker heartbeat is fresh; the watcher heartbeat is fresh and reports `healthy-idle` or bounded `catch-up`, not `degraded`/paused (and, at startup, db-dependents waited for Postgres before their first query) | Freshness and the watcher's own observation state are the only ongoing signals here. `healthy-idle` means a deterministic observation cycle drained; `catch-up` means its durable cursor still has work and is healthy while making forward progress; `degraded` is reserved for an actual error, pause, blind scope, or repeated no-progress. **`depends_on: condition: service_healthy` orders startup only** — if Postgres drops *after* startup while an idle worker/watcher keeps writing fresh heartbeats, the container can still show healthy. Ongoing DB health is reflected by `/readyz` and the API container healthcheck that targets it (OBSSTAB-01), **not** by the worker/watcher container probe. `ollama` has an in-image CLI healthcheck. |
| Companion-UI `/healthz` | the UI process reached the **upstream** runtime API | Probes the upstream since **OBSSTAB-11 (#2618)**: it calls `/api/health` and returns `503 {"ok": false, "upstream": "unreachable"}` when the runtime is down (was an unconditional `200`, so the UI read green while every request 502'd). The same fix applies in production via the shared `make_handler` factory. |

**Cross-check:** after OBSSTAB-01/-11, the **DB-aware** signals — `/readyz` and the API container
healthcheck that targets it, plus the companion-UI `/healthz` — go red while Postgres (or, for the
UI, the whole upstream) is down. The worker/watcher **container** probe is *not* DB-aware: it tracks
heartbeat freshness (plus watcher observation state), so it can still read healthy during a
post-startup DB drop (see its row). `HealthContract.evaluate()` also exposes the same distinction as
`watcher_observation.state` (`healthy-idle` | `catch-up` | `degraded`) with `pending` and `healthy`
booleans; this does not turn watcher catch-up into an outbox/readiness failure. A paused watcher also
carries the stop reason in `watcher_observation.reason`. The
intentional always-green exceptions are `/healthz` (liveness, never dependency-aware) and
`/agent/health` (residual, documented above). Active-LLM reachability is **not** a Fas 0 readiness
gate (deferred to #2621) — an LLM outage is surfaced through the operator's "Minne" group, not `/readyz`.

The rich `/api/health` diagnostic is not a container liveness target: API container healthchecks use
`/readyz`, while `/healthz` remains the unconditional process-liveness endpoint. `/readyz` and
`/status` likewise run synchronous contract evaluation off the event loop.
