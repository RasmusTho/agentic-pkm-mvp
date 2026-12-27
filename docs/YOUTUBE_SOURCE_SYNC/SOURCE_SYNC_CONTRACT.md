State: Partially implemented normative contract. `Shipped V1 product boundary` remains the user-facing product authority. YSS-07 (#3922) delivers the bounded subscription registry/RSS discovery path, policy filters, and per-source receipts; scheduling, backfill, status surfaces, and other broader sections remain deferred or target state.
Doc role: Capability contract
Authority: Owns the source-registry shape, AcquisitionRequest contract, cursor discipline, sync event topics/payloads, settings keys and scopes, reason-code taxonomy, quota accounting, and the media-retention policy for this capability. Subordinate to `docs/EVENTS.md` (envelope/idempotency), `docs/KNOWLEDGE_ACQUISITION/SOURCE_PLUGIN_CONTRACT.md` (plugin interface), `docs/CONCEPTS/VAULT_AND_SETTINGS_CONTEXT.md` (settings scopes), and `docs/SECURITY.md` (secret baseline).

# Source Sync Contract

Task files in this directory reference these sections instead of restating them. Field names are
normative; storage column names may differ only where a store port requires it, never in meaning.

## Shipped V1 product boundary (owner directive 2026-07-21)

The current product route is deliberately smaller than this directory's future-facing data
shapes: one OAuth account, exactly one enabled `inbox_playlist`, explicit manual sync,
and minimal connected/degraded status with `last_success_at` and one sanitized latest error.
The 2026-09-22 owner continuation of YSS-06 (#3921 / PR #5616) adds gated discovery scheduling
for this Inbox, with a durable lease, pause, source backoff, and restart reconciliation. YSS-07
adds an internal `subscription_feed` registry/RSS path through Takeout import, per-source policy,
filters, and cursor-bound receipts. It does not widen the one-Inbox V1 product route with
subscription setup, other playlist products, backfill, analytics, broad CLI/UI, or full-media
outcomes. The watcher tick performs Inbox discovery and durable enqueue only; `youtube-inbox-dev
drain` remains the separate operator acquisition path. Every acquired result remains a
review-required draft candidate and is never automatically promoted into knowledge.
The Inbox V1 route uses the existing acquisition lineage events. YSS-07 adds per-source
`youtube.sync.*` receipts only for `subscription_feed`; it adds no global receipt or scheduler-owned
sync receipt.

## Source registry (YSS-01; read by YSS-03..11)

One durable row per followed collection, per account binding, in the channel database (Alembic
migration + memory fallback for `not_pg` tests — the PDM store discipline, no private persistence
mechanism).

| Field | Meaning |
| --- | --- |
| `binding_id` | stable UUID primary key — **the** source identity; never the title |
| `account_binding_id` | UUID of the OAuth account binding (nullable: RSS/public sources need none) |
| `collection_kind` | `inbox_playlist` \| `owned_playlist` \| `liked_videos` \| `public_playlist` \| `subscription_feed` |
| `collection_ref` | source-native stable id: playlist ID (`PL…`, `LL` for Liked) or channel ID (`UC…`). Never a title |
| `title` | human-visible display title, refreshed opportunistically from the source; display-only |
| `enabled` | bool; disabled sources keep rows, cursors, and history |
| `discovery_mode` | `api_poll` \| `rss_poll` \| `backfill_only` |
| `poll_interval_seconds` | positive int; per-source override of the kind default |
| `priority` | `high` (inbox) \| `normal` |
| `cursor` | opaque JSON per adapter (see §Cursor discipline); mutated only by its adapter |
| `last_attempt_at` / `last_success_at` | timestamps of the last poll attempt / last successful poll |
| `last_error` | JSON `{reason_code, detail, at}` or null; cleared on success |
| `acquisition_policy` | JSON: `{mode, policy_version, extractor_ids, extractor_requirements, captions, media, filters?}` — see §Acquisition policy |
| `provenance` | JSON: how the binding was created — `{origin: user_pick \| takeout_import \| manual_add, at, detail}` |
| `created_at` / `updated_at` | timestamps |

Integrity rules (enforced in the service layer so the memory backend behaves identically, plus DB
constraints where expressible):

- unique `(collection_kind, collection_ref, account_binding_id)` — no duplicate bindings;
- **exactly one enabled `inbox_playlist` per `account_binding_id`** — "Change inbox" is an atomic
  swap, never a second inbox;
- `poll_interval_seconds` validated to `[60, 604800]`; the inbox default (180) and other defaults
  come from settings (§Settings), overridable per source;
- unsupported special lists are rejected at registration with `reason_code=source_unsupported`:
  Watch Later (`WL`) and Watch History (`HL`) by ID, with a legible explanation that the official
  Data API does not expose them — never a cookie/scraping fallback;
- environment isolation comes from DB-per-channel plus per-channel token stores (INV-YSS-7);
  registry rows carry no environment column.

## Acquisition policy (YSS-01; consumed by YSS-04/05/07/08)

`acquisition_policy.mode`, in increasing acquisition depth:

| Mode | Effect on a discovered item |
| --- | --- |
| `discover_only` | record discovery (registry/events only); no request, no vault note |
| `candidate_metadata_only` | durable request; pipeline runs the `metadata_only` producer: one metadata-only yt-dlp request, immutable raw + `normalize_metadata@1` evidence, and a review-required candidate with no transcript fetch or extractor |
| `acquire_transcript` | durable request; full existing pipeline (metadata + captions/ASR + extractors + candidate) |
| `acquire_if_filter_matches` | as `acquire_transcript` when the declared filter (language/duration/channel allowlist) matches; otherwise a traced `discover_only` rejection |

Defaults: playlist-shaped sources (`inbox_playlist`, `owned_playlist`, `liked_videos`,
`public_playlist`) default to `acquire_transcript`; `subscription_feed` defaults to
`discover_only`. `policy_version` is a positive integer stamped into requests; the registry owns
its increments through `update_acquisition_policy`, which merges a validated patch, bumps once for
an effective change, leaves no-op versions unchanged, and removes obsolete filters when leaving
filter mode. Changes affect future discoveries only (no retroactive re-acquisition without
explicit backfill).

`acquire_if_filter_matches` requires a non-empty `filters` object. Supported criteria are
`language_allowlist` (non-empty list of valid lowercase two-letter ISO 639-1 primary codes),
`min_duration_seconds` and `max_duration_seconds` (finite nonnegative numbers, inclusive), and
`channel_allowlist` (non-empty list of exact `UC` channel IDs). At least one criterion is
required; criteria are ANDed. Unknown keys, empty lists, duplicate values, invalid ranges, and
filters on other modes fail registry validation before egress. A channel-only filter uses the
subscription binding ID without a metadata request. Language/duration criteria use the existing
logged-out metadata-only `yt_dlp_extract_metadata` path and do not request captions, media,
cookies, or credentials. Missing required metadata degrades with
`filter_metadata_unavailable`, leaves the cursor unchanged, and creates no false completion.
A proven match queues an effective `acquire_transcript` snapshot; a proven nonmatch records traced
discovery without a request.

Acquisition request identity remains `(source_kind, item_ref, policy_version)` across sources.
When a second binding resolves to the same request identity with a different effective policy
snapshot, enqueue fails closed with `policy_conflict`; the existing snapshot is not replaced and
the new source cursor does not advance. The source's discovery is still traced, and the operator
must resolve the conflicting source policy before retry. RSS sync reports the reason in its degraded
receipt. The V1 Inbox records the Inbox discovery trace and exposes the same sanitized reason through
its sync result and status surface instead of labeling the conflict as a storage outage. Equal
snapshots retain the shared request and merged discovery provenance.

Only `acquire_transcript` is reachable through the shipped V1 Inbox operator route. The metadata-only
producer is available to durable requests from future discovery consumers; subscription discovery
and its operator surfaces remain separate delivery work. Metadata-only ignores inherited `captions`
settings, accepts `captions: false`, and rejects explicit transcript extractor selections before
source egress. Transcript-mode `captions: false`, media archival, and unknown modes remain
fail-closed.

When `extractor_requirements` is present, it must classify every selected `extractor_id` exactly
once as `required_for_materialization` or `optional_for_materialization`. Registry validation,
discovery request snapshots, queue validation, and drain execution preserve this declaration
unchanged. Missing declarations retain the V1 compatibility default: every selected extractor is
required. A malformed or mismatched declaration is rejected before extractor execution.

## AcquisitionRequest (YSS-04; produced by YSS-05/07/08, drained by the operator path)

Source-independent durable work item. **Identity:** `request_id = uuid5(namespace,
"{source_kind}:{item_ref}:{policy_version}")` — the idempotency rule *one request per
(source_kind, item_ref, policy_version)*.

| Field | Meaning |
| --- | --- |
| `request_id` | deterministic UUID primary key (above) |
| `source_kind` | `youtube_url` (existing vocabulary; new sources bring their own) |
| `item_ref` | source-native stable item id (11-char YouTube video id) |
| `source_ref` | canonical URL for the item |
| `status` | `pending` \| `in_progress` \| `completed` \| `dead_lettered` (retryable failure stays `pending` with `next_attempt_at` in the future) |
| `priority` | `high` \| `normal` — inherited from the discovering source; drain order `(priority, requested_at)` |
| `requested_at` / `completed_at` | timestamps |
| `attempts` | int; incremented per drain attempt |
| `next_attempt_at` | timestamp gate for retry backoff (see §Retry and backoff) |
| `last_failure` | JSON `{reason_code, error, at}` or null — error text is exception-class + safe message, never tokens |
| `discovery_triggers` | JSON array, append-only: `{binding_id, collection_kind, playlist_item_id?, discovered_at, trigger: poll \| backfill \| manual}` — full multi-source provenance |
| `policy_snapshot` | JSON copy of the effective acquisition policy at enqueue + `policy_version` |
| `trace_id` | correlation id propagated into `acquire_youtube` and stage events |
| `content_identity` / `artifact_path` | filled on completion from the `AcquisitionReceipt` |

State rules:

- Insert is idempotent (`ON CONFLICT (request_id)` → append the new trigger to
  `discovery_triggers`, update nothing else). Playlist-item identity is provenance
  (`playlist_item_id` in the trigger), never request identity — the same video in N lists is one
  request (INV-YSS-2).
- `completed` requires the KA terminal outcome: `AcquisitionReceipt.ok` with candidate written or
  traced dedup no-op (INV-YSS-3). A WriteGuard block (`blocked=True`) or transient failure resets
  to `pending` with `reason_code` + backoff; it never dead-letters and never completes.
- `dead_lettered` is explicit, item-scoped, and reserved for terminal per-item outcomes (KA stage
  dead-letter surfaced, or attempts exhausted); it emits `acquisition.failed` with
  `terminal: true` and is listable/retryable by operator command.
- Restart recovery: rows stuck `in_progress` past a stale threshold are reset to `pending` (the
  drain re-run converges through KA idempotency). The operator drain refreshes `updated_at` with
  the expected attempt generation while its synchronous pipeline call is active, so a long live
  acquisition is not mistaken for a crashed attempt; when the process exits, heartbeats stop and
  the normal stale threshold recovers the row.
- Every completion, retry, or terminal transition from `in_progress` carries the claimant's
  expected attempt generation. Memory and Postgres writers compare request id, status, and attempt
  atomically; a stale attempt cannot mutate a newer `in_progress` claimant or emit its outcome.
  Explicit terminal cleanup from `pending` remains generation-less because no claimant owns it,
  but its atomic writer predicate is `status = pending`; a concurrent claim makes that cleanup a
  guard miss instead of disposing the new `in_progress` attempt.

## Cursor discipline (YSS-05/07; guarded by YSS-06)

Cursors are opaque per-adapter JSON in the registry row, durable in the channel DB, and advanced
only under INV-YSS-1 (*request-before-cursor*):

- **V1 Inbox adapter (YSS-05):** cursor records playlist items already covered by durable
  requests. The existing client returns its bounded newest-first `playlistItems.list` result;
  unknown items get requests *before* the cursor moves. An ETag `304` is a successful no-change
  poll (updates `last_success_at`, nothing else). A poll that fails (auth/API/network/persistence)
  mutates neither cursor nor known-set, records a sanitized `last_error`, and emits no false
  completion (INV-YSS-4). Historical enumeration/backfill remains deferred.
- **RSS channel adapter (YSS-07):** cursor is newest-published-seen per feed plus recent entry ids;
  durable request rows or traced discovery dispositions are written before cursor advance. A
  required filter-metadata failure leaves the cursor unchanged. Cursor success state and its
  `youtube.sync.completed` receipt commit in one canonical DB transaction; inability to open or
  write that transaction never advances the cursor. Finalization compares the cursor snapshot read
  at poll start; an overlapping stale poll is superseded and cannot rewind newer progress or emit a
  stale success receipt. The current RSS response window bounds incremental reach — anything past
  the window is backfill's job.
- **Backfill (YSS-08):** does not use the incremental cursor; it enumerates via yt-dlp
  `--flat-playlist` (logged-out) or full API pagination, diffs against existing
  requests/dispositions, and enqueues only the gap. It never rewinds an incremental cursor.

Scheduled and manual discovery publish shared database effects only inside an ownership
transaction: the lease row is locked and its current holder checked on the same Postgres
connection used by the effect. This covers request enqueue plus outbox, stale-request reset,
source cursor/failure/auth status, account auth status, source backoff, and `last_tick`.
A contender skips an admitted effect even when the TTL expires; an old holder paused before
admission is refused after takeover. Losing the database session rolls back its effect.
Memory mode provides equivalent exclusion for local execution. This is per-effect atomicity,
not a transaction across the entire poll. Quota spending remains monotonic API accounting;
node-local encrypted credential files retain the V1 safety floor and are not part of a
cross-resource database/filesystem transaction.

## Event topics (YSS-04/05/06/07; schemas registered per KERNEL-08)

The Inbox V1 route uses the source-discovery and acquisition topics. YSS-07 additionally emits the
two per-source `youtube.sync.*` receipts shown below for `subscription_feed`; no global or
scheduler-owned sync receipt is defined here.

All on the canonical DB outbox via `write_outbox_event` with `derive_idempotency_key` — never the
Heimdal observation log, never embedding payloads. Versioned schemas under
`schemas/events/<topic>.v1.schema.json`; envelope `source` is `knowledge_acquisition.source_sync`.
These are lineage/receipt events (not dispatched commands); registration gives write-time
validation, and any future consumer follows the KA-07 route pattern.

| Topic | Emitted when | Payload (beyond envelope) | Idempotency key basis |
| --- | --- | --- | --- |
| `youtube.source.discovered` | a not-previously-disposed item is seen in a source | `binding_id, collection_kind, collection_ref, item_ref, playlist_item_id?, trigger` | `(topic, binding_id, item_ref)` — re-discovery of the same item in the same source dedups |
| `acquisition.requested` | a request row is first created | `request_id, source_kind, item_ref, policy_version, priority, trigger_count` | `(topic, request_id, policy_version)` |
| `acquisition.started` | a drain attempt begins | `request_id, attempt` | `(topic, request_id, attempt)` — each attempt is a distinct event |
| `acquisition.completed` | a request reaches `completed` | `request_id, attempt, content_identity, artifact_path?, dedup_noop` | `(topic, request_id, attempt)` |
| `acquisition.failed` | an attempt fails (retryable or terminal) | `request_id, attempt, reason_code, terminal, next_attempt_at?` | `(topic, request_id, attempt)` |
| `youtube.sync.completed` | a YSS-07 subscription RSS poll ends successfully | `binding_id, collection_kind=subscription_feed, collection_ref, run_id, discovered, enqueued, deduped, filtered_out, not_modified=false, duration_ms, quota_units_spent=0` | `(topic, binding_id, run_id)` |
| `youtube.sync.degraded` | a YSS-07 subscription RSS poll ends degraded | `binding_id, collection_kind=subscription_feed, collection_ref, run_id, reason_code, detail, duration_ms` | `(topic, binding_id, run_id)` |

Receipt sufficiency: request rows + these events must answer — why a candidate exists (triggers),
which source discovered it and when, whether it was deduplicated, which step failed, whether the
cursor advanced, when the next retry is due, and which account/environment ran the job — all
without exposing a secret (INV-YSS-5). YSS-09 ships the typed read-only projection over this
substrate (the `settings_receipts`/`promotion_receipts` pattern).

## Reason codes (all surfaces: `last_error`, events, health, UI, CLI)

`auth_missing` (no binding), `auth_key_missing` (token store key absent — fail-closed),
`auth_expired`, `auth_revoked`, `auth_disconnected` (operator action), `quota_exhausted`,
`api_unavailable` (5xx/timeout), `network_error`, `source_gone` (404/private-without-access),
`source_unsupported` (Watch Later / Watch History), `rss_feed_unavailable`, `rss_feed_invalid`,
`rss_feed_too_large`, `source_mismatch`, `filter_metadata_unavailable`, `policy_conflict`,
`writeguard_blocked`, `pipeline_dead_letter`,
`policy_unsupported` (queued acquisition mode/depth has no delivered production path),
`paused_global`, `paused_source`, `runner_offline` (staleness derived, not self-reported),
`media_policy_disabled`, `inbox_missing` (the V1 operator route has no enabled Inbox). UI copy maps these through the Companion UI's single degraded-copy module;
unknown codes fail closed to the generic degraded message.

## Settings model (YSS-01; surfaces in YSS-10/11)

Via the existing `SettingsService` registry — no parallel settings format. Vault-shared file:
`<vault>/settings/youtube.md`. The table includes future-facing settings vocabulary; it does not
claim that every key has a shipped consumer or UI. YSS-06 consumes the two accepted runtime gates
and uses per-source cadence overrides. The shared `youtubeSync.enabled` master switch also pauses
manual Inbox sync; `youtubeSync.runnerEnabled` controls only the unattended watcher. It adds no
acquisition-concurrency setting.

| Key | Scope | Default | Notes |
| --- | --- | --- | --- |
| `youtubeSync.enabled` | vault-shared | `false` | master switch; flipped by completing setup |
| `youtubeSync.inboxPollSeconds` | vault-shared | `180` | validated `[60, 3600]` |
| `youtubeSync.playlistPollSeconds` | vault-shared | `3600` | validated `[300, 86400]` |
| `youtubeSync.subscriptionsPollSeconds` | vault-shared | `21600` | 6 h; validated `[3600, 86400]` |
| `youtubeSync.reconcileIntervalDays` | vault-shared | `7` | weekly gap repair |
| `youtubeSync.maxConcurrentAcquisitions` | vault-shared | `2` | future acquisition fan-out; not added or consumed by the discovery-only YSS-06 tick |
| `youtubeSync.subscriptionDefaultPolicy` | vault-shared | `discover_only` | conservative; shown in setup |
| `youtubeSync.captionsEnabled` | vault-shared | `true` | transcript acquisition on |
| `youtubeSync.mediaDownloadEnabled` | vault-shared | `false` | §Media retention policy |
| `youtubeSync.runnerEnabled` | vault-local | `false` | which machine runs the sync loop; DB lease remains the hard guard |

Not settings (runtime-operational state in the channel DB, per §Registry/§Request): cursors,
leases, heartbeats, last-sync, retry state, dead letters, schedule state. Not settings values
(app-local/private bindings only): account binding metadata, OAuth client env-var *names*, token
store *path*, local Takeout import path. Candidate posture (`requires_review: true`,
`review_state: draft`) is **not configurable** (INV-YSS-8).

`youtubeSync.enabled` and `youtubeSync.runnerEnabled` join `RUNTIME_GATING_SETTINGS` (writes gated
by WriteGuard + durable settings receipt). Each runtime-gating key is accepted only from its
registered owner file (`youtube.md` for the shared master switch, `local.md` for the machine-local
runner switch); a cross-file override is ignored with a `SettingsValidationError` and no success
receipt. Runtime consumers use `SettingsService.resolve_accepted_runtime_gating`, which derives
accepted state for the two issue-authorized YouTube gates from identity-bound durable
governed-write receipts in serialized durable append order, deduplicated by validated operation
identity, and fails closed to the registered default;
raw `SettingsService.resolve` remains the operator/provenance view and is not a runtime-gating
authority accessor. Deleting an owner file is a governed reset to its registered default; a failed
or deferred reset remains pending for retry, and deletion of the vault-local owner retains its
accepted identity only while the surviving vault owner still proves the same vault. A git-synced
arrival replays through the same local gate with `surface='sync'` and `actor='sync'`, never as a
local human receipt. The watcher identifies that production provenance only when the exact observed
bytes match the clean tracked Git snapshot and remain unchanged through durable acceptance; watcher
state advances only that accepted digest, so a later generation remains pending rather than being
marked seen. Durable receipts carry the registered owner filename, never the vault path.
Modified/untracked, raced, receipt-failed, or non-Git observations remain local or deferred rather
than receiving stale sync attribution.
Validation errors degrade to defaults with a
`SettingsValidationError`, never silently apply. Effective values, scope, and source file are
shown by the capability doctor
(`youtube-sync doctor`) via `EffectiveSetting` provenance.

## Secrets and private bindings (YSS-02)

Per `docs/SECURITY.md`, ADR-0046 (zero secrets in the public tree), the private-bindings posture
(ADR-0044 D2), and `docs/LOCAL_SECRET_PROVISIONING/` (host secret boundary):

- OAuth client credentials resolve from environment (`YOUTUBE_OAUTH_CLIENT_ID` /
  `YOUTUBE_OAUTH_CLIENT_SECRET`), provisioned per host through the local secret-provisioning
  boundary. CLI and watcher composition supply the host runtime-file lookup to the OAuth client
  and token store. Explicit environment values take precedence. The host reader validates the
  private runtime file, and the token store validates the encryption key before use. Settings
  and receipts may name the env vars, never their values.
- Tokens (refresh/access) live in an encrypted-at-rest token store file (AES-256-GCM via the
  existing `cryptography` dependency, mirroring `app/heimdal/raw_store.py`): path is an app-local
  binding (default under the channel runtime dir; never the vault, never the repo), key from
  `YOUTUBE_TOKEN_STORE_KEY` (32 bytes, same provisioning boundary). Missing key with an existing
  binding ⇒ `auth_key_missing` degraded state — never a plaintext fallback (fail closed).
- A default-path upgrade migrates the dev-only former process-CWD-relative encrypted store into the
  dev channel root before status/refresh reads. Discovery covers the launch CWD, canonical checkout,
  and registered linked worktrees; test/prod never claim the unscoped legacy authority. The migration
  is permission-checked and fsyncs both file content and the target directory's parent link,
  atomically published without replacement, byte-verified before legacy deletion, and retry-safe
  across interrupted equal dual states. Multiple legacy locations, divergent or unsafe states fail loud and preserve every
  encrypted copy; a default target that aliases the unscoped legacy path is refused in every
  channel using physical and normalized path identity, and an explicit `YOUTUBE_TOKEN_STORE_PATH`
  is never auto-migrated. Wrong-type leaves fail without blocking migration, status, or refresh.
- Redaction: all sync surfaces route through redaction-aware serialization; field names carry
  `token`/`secret`/`credential` tokens so existing key-name redactors match. Exception text from
  the OAuth/HTTP layer is sanitized (status + class, never response bodies that may echo tokens).
- Disconnect revokes at the provider (`oauth2.googleapis.com/revoke`). A transport/408/429/5xx
  failure retains the encrypted token as retry authority, returns a sanitized retryable/degraded
  result with the existing `api_unavailable` reason code, and leaves dependent sources, cursors,
  acquired artifacts, raw records, and receipts
  unchanged. Success or permanent provider rejection deletes the token record and disables
  dependent sources with `auth_disconnected`; acquired artifacts are never deleted.

## Egress posture (YSS-02/03/07/08)

Declared hosts, all TLS, allowlisted at the client layer (SSRF guard — refuse any other host or a
redirect off-list): `www.googleapis.com` (Data API), `accounts.google.com` +
`oauth2.googleapis.com` (OAuth device/token/revoke), `www.youtube.com` (RSS feeds + yt-dlp),
`googlevideo.com` (existing fetch path, unchanged). Item refs are validated as 11-char video ids /
`PL*`/`UU*`/`LL*` playlist ids / `UC*` channel ids before any URL is built. Bounded pagination
(page cap per poll), bounded response size, request timeouts, and politeness sleeps on yt-dlp
  paths (existing constants) apply everywhere. The YSS-07 RSS fetch uses the fixed channel-feed
  URL, refuses redirects, times out after 10 seconds, caps the response at 1 MiB and entries at
  100, and refuses DTD/entity declarations before parsing. Filter metadata uses the existing
  metadata-only yt-dlp boundary; it does not request captions or media.

## Quota accounting (YSS-03/06/09)

Data API reads cost 1 unit per call against the project's 10,000/day default. The client counts
units per UTC day (durable counter in the channel DB), surfaces
`quota: {spent_today, budget, exhausted}` in status/doctor, and treats a 403
`quotaExceeded`/`rateLimitExceeded` as `quota_exhausted` degradation with backoff to the next UTC
window — never as source emptiness. ETag `304`s still spend quota (documented Google behavior);
their value is payload/processing reduction. Expected steady-state spend (inbox @180 s + 10
playlists @1 h + subscriptions on RSS) is well under 1,000 units/day; the accounting exists to
make misconfiguration visible, not to micro-optimize.

## Retry and backoff (YSS-04/06)

YSS-06 persists source failures and attempt time separately from the source registry. Its
reason-coded backoff uses base 60 s, factor 4, and cap 6 h, added to the effective source interval;
raising polls also record an attempt. Existing manual Inbox sync enters the same scheduler lease
and backoff path, bypassing the due-time check without resetting failure backoff. It introduces
no new CLI/UI family. When the scheduler observes a disabled source, it clears that source's
failure streak; after re-enabling, the normal source cadence controls the next automatic poll.

Jitter and next-quota-window scheduling remain target-state refinements of the broader contract;
the delivered scheduler uses the deterministic capped source backoff above. Per-item attempts
remain the acquisition queue/drain concern. Attempts exhaust into `dead_lettered` only for
per-item terminal outcomes (default max 8 attempts); source-level degradation never dead-letters
items that were never attempted.

## Media retention policy (fields YSS-01; enforcement YSS-04/06; engine deferred)

Acquisition depth (metadata + captions/transcript + candidate) is the default and only shipped
behavior. Full media (video/audio file) archival is a distinct policy that ships **disabled**:

- `youtubeSync.mediaDownloadEnabled=false` default; per-source `acquisition_policy.media` object
  (`{enabled, max_quality, format, storage_binding, min_free_gb, retention_days, checksum: true}`)
  validated but refused at enforcement (`media_policy_disabled`) while the engine is undelivered.
- The archival engine is a separate follow-up issue, `agent:needs-human`-gated on an explicit
  owner review of YouTube ToS and the product's rights/retention posture. The Data API grants no
  general media-download right for third-party videos; nothing in this capability claims it does.
- Storage location must be a configured private binding (no hardcoded path); disk quota + minimum
  free space + retention + checksum/content-identity + cleanup receipts are engine requirements
  recorded here so the policy fields ship complete.
