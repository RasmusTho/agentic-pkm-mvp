State: Pragmatic V1 operator contract. A narrow dev-only Inbox CLI is delivered; no broad CLI or Companion UI is delivered by V1.
Doc role: Operator runbook
Authority: Owns the currently delivered manual route for one YouTube account and one Inbox.

# YouTube Source Sync V1 — Operator Runbook

## Boundary

V1 provides core application routes, not a broad command family:

- connect/status/disconnect: `YouTubeAccountBinder` in
  `app/knowledge_acquisition/youtube_oauth.py`;
- select one Inbox, sync once, inspect status: `YouTubeInboxSyncV1` in
  `app/knowledge_acquisition/playlist_discovery.py`.

The bounded [YSS-06 continuation](SCHEDULE_AND_OPERATE_CONTINUOUS_SYNC.md) adds discovery-only
scheduling when both accepted runtime gates are enabled; it does not automatically drain requests.
There is no end-to-end next-sync promise, UI setup wizard, multi-playlist configuration,
Takeout/RSS import, backfill command, analytics view, or full-media route.

## Account connection

Use the [normal secret writer](../LOCAL_SECRET_PROVISIONING/README.md) to provision the
shared OAuth client and prepare each encrypted store. Run the command inside the matching
API service with the delivered runtime bindings. A missing or mismatched explicit
`PKM_ENVIRONMENT` fails before device consent. PROD requires the native handoff and
has no Keychain fallback. Keep credential values and device codes out of logs and receipts.

```bash
python -m app.cli youtube-auth connect --environment dev
python -m app.cli youtube-auth connect --environment test
python -m app.cli youtube-auth connect --environment prod
```

Choose the command matching the active channel. Confirm the owner account with Google
and check the sanitized account status in that channel. A connected account does not
select a playlist or enable ingestion.

## Dev command

After connecting, use the dev-only Inbox route for the existing manual operations. Rematerialize
the declared binding for each invocation; the connect command's temporary file is removed when it
exits:

```bash
PKM_ENVIRONMENT=dev python -m app.ops.host_secret_bootstrap --channel dev --consumer youtube-auth-cli -- \
  python -m app.cli youtube-inbox-dev select \
  --account-binding-id <binding-id> --playlist-id <owned-playlist-id>
PKM_ENVIRONMENT=dev python -m app.ops.host_secret_bootstrap --channel dev --consumer youtube-auth-cli -- \
  python -m app.cli youtube-inbox-dev sync \
  --account-binding-id <binding-id>
PKM_ENVIRONMENT=dev python -m app.ops.host_secret_bootstrap --channel dev --consumer youtube-auth-cli -- \
  python -m app.cli youtube-inbox-dev drain --max 5
PKM_ENVIRONMENT=dev python -m app.ops.host_secret_bootstrap --channel dev --consumer youtube-auth-cli -- \
  python -m app.cli youtube-inbox-dev status \
  --account-binding-id <binding-id>
```

`connect` prints the provider's device-consent URL and user code, waits for approval, and returns
the non-secret binding id. `select` resolves the stable id against playlists owned by that OAuth
account and refuses a different second Inbox. `sync` performs exactly one synchronous V1 poll and
enqueues what it discovers; `drain` then runs up to `--max` already-enqueued requests through the
acquisition pipeline in that one invocation, claiming one row at a time and refusing before the
first claim when no vault is selected. `status` emits only the sanitized account and Inbox views.
This route uses OAuth with the minimal `youtube.readonly` scope for both consent and YouTube Data
API access. It has no public API-key
authentication surface and exposes no scheduler, backfill, or multi-playlist operations.

## Optional DEV and TEST Keychain setup

Use a user-owned Google Cloud OAuth client with the YouTube Data API v3 enabled and the minimal
`youtube.readonly` scope. Provision the three declared bindings through the existing host-secret
boundary, using the selected channel and the `youtube-auth-cli` consumer:

```text
<channel>:youtube-auth-cli:youtube.oauth-client-id
<channel>:youtube-auth-cli:youtube.oauth-client-secret
<channel>:youtube-auth-cli:youtube.token-store-key
```

The client id, client secret, and 32-byte token-store key are never written to tracked config,
vault content, logs, events, or receipts. `youtube-auth connect --environment <channel>`
materializes the mode-0600 temporary binding and composes the shared `YouTubeAccountBinder`
writer boundary; it does not implement a second lock or credential state machine. The same
channel-scoped declarations are delivered only to the API and watcher runtime consumers when
configured; the outbox worker receives no YouTube grant. Calling binder methods directly is an
internal application route, not a supported operator invocation.

The API and watcher use one Google client across DEV, TEST and PROD. Token-store
keys stay with the data they protect. A new installation generates its key through
the normal writer. Never move an account session between channels.

## Manual Inbox route

The calling application constructs one `YouTubeInboxSyncV1` instance pinned to the connected
`account_binding_id`, existing `SourceRegistry`, `AcquisitionRequests`, YouTube API client, and
OAuth status callback. The manual sequence is:

1. `select_inbox(playlist_ref=<stable playlist id>, title=<display title>)`
2. `sync_now()`
3. `status()`

`select_inbox` is idempotent for the same playlist and rejects a different second Inbox. It does
not expose owned/public/Liked multi-source configuration. Before reading source state or claiming
the shared lease, `sync_now` checks the accepted vault-shared `youtubeSync.enabled` master switch;
when paused it returns `paused_global` without polling or egress. The vault-local
`youtubeSync.runnerEnabled` switch controls only the unattended watcher. When enabled, `sync_now`
calls the production `poll_source` path exactly once. `status` returns only:

```json
{
  "status": "connected | degraded",
  "last_success_at": "timestamp or null",
  "latest_error": {"reason_code": "...", "detail": "sanitized copy", "at": "..."}
}
```

No token, provider body, or credential-bearing field is forwarded. A successful poll clears the
latest error. A failed poll preserves the prior cursor and last success and records a sanitized
reason. The manual sync receipt contains only status, discovery/enqueue/dedup counts,
`not_modified`, and optional reason code.

## Candidate outcome

Before draining, check the effective Product routes for both `extract.synthesis` and
`extract.claims`. A connected YouTube account does not verify model access. If an existing
vault selects `mock`, use the task policies in `settings/llm_routing.md` described in
[LLM routing](../LLM_ROUTING.md). Set each task's primary to the approved structured chat
model ID and its fallback mode to `never`. Preserve existing policies and check the active
clone profile after settings compilation. Verify both extractors on a sample before a batch.

The Product client requests segment indices. The extractor reads timestamps from those
normalized segments and checks the full result against the artifact schema before writing.
A missing or invalid index fails extraction. A successful discovery poll alone gives no
evidence that a draft exists.

New Inbox videos enter the existing durable acquisition queue. `sync` fills that queue; nothing
empties it on its own, so an operator runs `drain` to acquire the queued rows. When available
material drains successfully, the result is a `youtube_source_note` candidate with:

- `authority.requires_review: true`
- `review_state: draft`
- `triage_state: captured`

The Inbox route never calls knowledge promotion. Human review remains the only path to higher
knowledge standing.

Each `drain` invocation is one bounded pass and nothing more: it holds no scheduler lease, keeps
no schedule, and leaves no process running. YSS-06 (#3921) schedules discovery and enqueue only;
queued requests are acquired only when an operator runs the drain command. While a claimed row is
being acquired, the command refreshes its queue heartbeat with the attempt generation; a long live
pipeline run therefore remains in progress. Once the heartbeat stops and the stale threshold passes,
a scheduled tick with both accepted watcher gates open or a manual `youtube-inbox-dev sync` pass
(with the shared master switch enabled) resets the claim to `pending`. In a manual-only setup, run
`sync` before `drain` can claim that row again. Background acquisition remains a separate deferred
slice.

## Troubleshooting

| Reason | Meaning / action |
| --- | --- |
| `auth_missing` | connect the one OAuth account |
| `auth_key_missing` | restore the local token-store key; reconnect if the old key is unavailable |
| `auth_expired` / `auth_revoked` / `auth_disconnected` | reconnect; Inbox cursor and acquired artifacts remain |
| `inbox_missing` | select the one Inbox before `sync_now()` |
| `quota_exhausted` | wait for quota reset, then run manual sync again |
| `api_unavailable` / `network_error` | retry manual sync after provider/network recovery |
| `source_gone` | select an accessible owned playlist as Inbox |
| `policy_unsupported` | V1 requires the delivered `acquire_transcript` Inbox policy |

## Repository verification

The seven exact tests in
`tests/knowledge_acquisition/test_playlist_discovery.py` prove Inbox selection, production poll,
request-before-cursor, honest failure/status, manual routing, and review-required candidate output.
All network egress is stubbed. No real account, playlist id, or token is stored in fixtures.
