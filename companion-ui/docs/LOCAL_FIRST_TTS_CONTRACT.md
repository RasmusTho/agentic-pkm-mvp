State: Current Companion UI local-first TTS contract.
Doc role: Runtime API contract / local setup contract
Authority: Defines the shipped local-only TTS planning and synthesis boundary for Companion UI read-back.
Owner: Companion UI / runtime integration
Temporal class: operational
Review cadence: event-driven
Source of truth: code + local runtime setup
Last reviewed: 2027-01-02
Last verified against: `app/tts/**`, `tests/tts/test_tts_planning.py`, `tests/tts/test_tts_synthesis_mixed.py`, `tests/tts/test_tts_model_reuse.py`, `tests/tts/test_tts_cache.py`, `tests/api/test_companion_tts_api.py`, `tests/companion_ui/test_tts_readback.py`, `tests/companion_ui/test_tts_synthesis_timeout.py`

# Local-First TTS Contract

Companion UI read-back uses server-side local TTS by default. Browser/system TTS is not the default
path, and cloud TTS fallback is not part of this contract.

## Runtime Boundary

Endpoints:

- `POST /api/companion/tts/plan`
- `POST /api/companion/tts/synthesize`
- `GET /api/companion/tts/status`
- `GET /api/companion/tts/audio/{cache_key}.wav`

The plan endpoint normalizes text, skips fenced code blocks, detects or honors language, selects a
local voice provider, and returns a cache key plus provider availability, cache status, segments,
and warnings. It does not generate audio.

Requests whose text is empty after Markdown/text normalization are invalid for both planning and
synthesis. The API rejects normalized-empty input before provider selection, cache-key generation,
plan persistence, audio URL construction, or provider availability reporting.

The synthesize endpoint first checks the audio cache. If cached audio exists, it returns the cached
audio URL without invoking a provider. If audio is not cached, it invokes a local provider only when
`TTS_ENABLED=true`, `TTS_LOCAL_ONLY=true`, local model files exist, and the provider package or
command is available.

For mixed-language notes the synthesize endpoint routes per sentence segment: each `segments[]`
entry is synthesized with its own language's resolved voice and the per-segment WAVs are
concatenated into one audio artifact (see Provider Selection). A sentence that occurs more than once
in the same text is synthesized once and joined every time it occurs. Single-language notes are unchanged —
one voice, one provider call, and the same cache key as before.

Mixed Swedish/English synthesis and browser playback passed on TARS TEST on 2027-01-02 for the Daily
Briefing: Piper `sv_SE-lisa-medium` and Kokoro `bf_isabella` segments in one audio artifact, started
by one tap ([#3314 TEST receipt](https://github.com/RasmusTho/agentic-pkm-mvp/issues/3314#issuecomment-8305973431)). This proves that image and those voices on TEST. It sets no speed
guarantee and does not claim PROD.

The audio route serves only cache-key-addressed WAV files from `TTS_CACHE_DIR`. It does not expose
absolute filesystem paths.

The status endpoint is observational only. It reports active local-only/fallback policy, configured
model/cache/log paths, whether those paths exist and are outside the repo, whether already-existing
paths appear writable, provider/model availability for Piper `sv-SE` and Kokoro `en-US` / `en-GB`,
cache size/eviction policy, and the Mac mini operator receipt path. It never creates directories or
probe files; a path that does not yet exist is reported as non-writable. The receipt path records
runtime path/config evidence only; generated audio remains in the cache and must not be written to
the repo.

## Required Local Environment

The Mac mini Companion UI host keeps runtime TTS state outside the repo:

```text
TTS_ENABLED=true
TTS_LOCAL_ONLY=true
TTS_MODEL_DIR=/Volumes/T7/CompanionData/tts/models
TTS_CACHE_DIR=/Volumes/T7/CompanionData/tts/cache
TTS_LOG_DIR=/Volumes/T7/CompanionData/tts/logs
TTS_SV_VOICE=sv_SE-lisa-medium
TTS_EN_US_VOICE=bf_isabella
TTS_EN_GB_VOICE=bf_isabella
TTS_CACHE_MAX_GB=2
TTS_CACHE_EVICTION=lru
TTS_MAX_CONCURRENT_JOBS=1
TTS_MAX_CHARS_PER_REQUEST=4000
TTS_ALLOW_BROWSER_FALLBACK=false
TTS_ALLOW_CLOUD_FALLBACK=false
```

Model files and generated audio must not be stored in the repo. The external layout is:

```text
/Volumes/T7/CompanionData/tts/
  models/
    piper/
    kokoro/
  cache/
    audio/
    plans/
  logs/
```

### Containerized runtime (prod)

When the runtime runs in a container (the Mac mini prod deployment), the external-SSD root is
bind-mounted to a fixed container path and the `TTS_*_DIR` values above are the in-container paths:

- Host: `${TTS_HOST_ROOT}` (e.g. `/Volumes/T7/CompanionData/tts`) is bind-mounted to `/data/tts`
  (`docker-compose.yaml`, `api` service).
- Container: `TTS_MODEL_DIR=/data/tts/models`, `TTS_CACHE_DIR=/data/tts/cache`,
  `TTS_LOG_DIR=/data/tts/logs` (tracked, fixed for every channel).
- Machine-local values (`TTS_HOST_ROOT`, `TTS_ENABLED`) originate in the channel's untracked local
  environment (for prod, `.env.prod.local`) and are persisted together by
  `scripts/export_runtime_env.sh` into a same-directory temporary file that atomically replaces the
  generated runtime-env file selected by
  `config/deploy/<channel>.env`. Pinned deploys consume only that governed runtime-env snapshot:
  `scripts/deploy_channel.sh deploy <channel> <sha>` reads and parses one immutable file snapshot,
  fail-closes unreadable or malformed snapshots, validates the exact lowercase boolean and,
  when enabled, a readable/executable absolute directory outside the repo before any pin, migration,
  or Compose mutation. It forwards the two selectors through the Compose process environment so
  stale caller-shell values cannot win; it never sources or prints the runtime-env file and never
  passes that file as Compose's CLI `--env-file`. The bind uses
  `create_host_path: false`, so a validated external root that disappears before Compose fails
  instead of being recreated; disabled/non-deploy consumers bind the tracked empty
  `config/tts-disabled` fallback. Governed Compose child output is private and suppressed, except
  validated container IDs needed internally; failures emit a fixed redacted status. Rollback
  deliberately bypasses this deploy-only preflight and clears stale caller selectors so it always
  uses the tracked disabled fallback. The ordinary
  SHA-tagged app image bakes the `piper` command and importable `kokoro_onnx` dependency from one
  shared manifest on both `linux/amd64` and `linux/arm64`; the main image workflow verifies Piper
  CLI loading, Kokoro importability, application import, and health behavior on each platform. Its
  `app-image-tts-engine-proof.v1` receipt is package-presence proof, not model-backed synthesis, and
  records the exact probe scope plus each platform digest. Direct (non-container) hosts use the SSD
  paths above directly.
- Engine presence does not enable TTS. Models and generated audio remain on the external mount,
  `TTS_ENABLED` remains false by default, and local-only/no-fallback policy remains unchanged.

Provisioning runbook: `docs/runbooks/RUNBOOK_TTS_PROVISIONING.md`.

## Provider Selection

- `sv-SE` uses Piper voice `sv_SE-lisa-medium`.
- `en-US` uses Kokoro voice `bf_isabella`.
- `en-GB` uses Kokoro voice `bf_isabella`.

Voice selection is per sentence segment (#2114). The plan detects language per sentence
(`segment_by_language`) and resolves each segment's own voice; the plan's top-level `language` /
`provider` / `voice_id` describe the overall-dominant voice, while each `segments[]` entry carries
its own `language` / `provider` / `voice_id`. On synthesis, a mixed-language note is rendered by
synthesizing each segment with its segment voice and concatenating the per-segment WAVs into one
artifact. Because providers emit different sample rates (Piper 22050 Hz, Kokoro 24000 Hz),
concatenation upsamples every segment to a single common rate (the maximum source rate) so playback
is not corrupted. Granularity is the sentence segment only — embedded sub-sentence foreign terms
stay in the host-sentence voice (no term/word-level switching). Single-language notes keep one voice
and the same cache key; only mixed plans extend the cache key with the per-segment voice plan, so it
stays stable for identical normalized multi-segment requests.

Voices are configurable via `TTS_SV_VOICE`, `TTS_EN_US_VOICE`, and `TTS_EN_GB_VOICE` (defaults
above, accepted in the 2026-06-17 operator dogfood, #1702). The runtime selects the configured voice
independent of whether the model files are present locally; a missing model only flips provider
availability to false, so CI does not require model files.

Providers run locally only:

- Piper: `TTS_PIPER_COMMAND` when it is set; otherwise the installed `piper` Python package, in the
  API process; otherwise `piper` on `PATH`.
- Kokoro: `TTS_KOKORO_COMMAND` or `kokoro` on `PATH`; when no command exists, the optional
  local `kokoro_onnx` Python package can synthesize from `kokoro-v1.0.int8.onnx` and
  `voices-v1.0.bin`.

If both the package and the command are missing, the API reports the provider as unavailable instead
of falling back to browser/system TTS or a cloud API.

A provider that runs as a Python package keeps its voice model loaded in the API process from the
first synthesis, and loads it again when a model file changes. A command loads the model every time
it starts, so it is slower for short sentences.

## Synthesis Time

The UI server waits up to 600 seconds for `POST /api/companion/tts/synthesize`, in every profile.
This is longer than the slowest measured run with the longest allowed text
(`TTS_MAX_CHARS_PER_REQUEST=4000`), so a slow API that still works is not cut off. Other routes
keep their own limits.

Measured on 2027-01-01 in throwaway containers from the app image, with the models above, an empty
cache and no model loaded at the start. "Before" is without model reuse, the Swedish voice in the
API process and sentence reuse. The ranges cover two runs on TEST (2 cores) and four on DEV (limited
to 2 cores, with other work at the same time).

| Text | Audio | TEST before | TEST after | DEV before | DEV after |
| --- | --- | --- | --- | --- | --- |
| Mixed briefing, 317 characters, no repeated sentence | 19 s | 25.3-26.2 s | 19.8-21.2 s | 22.5-33.0 s | 13.7-21.0 s |
| Acceptance briefing, rebuilt from its fixture, 501 characters | 28 s | 33.9-36.4 s | 19.9-20.5 s | 29.4-46.5 s | 15.5-20.0 s |
| Longest text, English, 3965 characters | 238 s | - | - | - | 247 s |
| Longest text, mixed, 3983 characters, busy machine | 263 s | - | - | - | 356 s |

These are not upper limits. The live acceptance scenario on TEST, with the real text and the same
speech code, took 23.0 s, 24.1 s and 46.0 s in three runs the same day. The cause of the slow run is
not known.

Most of the remaining time is the English model itself, one second or more for each second of speech.
Synthesizing sentences in parallel gave no gain on 2 cores. With both models loaded, the process
used about 360 MB, compared with about 200 MB before.

## Cache and Logs

The cache is bounded by `TTS_CACHE_MAX_GB` and `TTS_CACHE_EVICTION=lru`. Cleanup is deterministic
least-recently-used over cache artifacts under `TTS_CACHE_DIR` and refuses repo-local cache roots.
Cache keys remain stable for identical normalized requests and rates.

Runtime logs and operator receipt files use `TTS_LOG_DIR`. The log root must be outside the repo in
operator deployments, or a test temporary directory in CI. CI must not require a real `/Volumes`
mount or model files.

## UI Boundary

The Companion UI dev server proxies TTS calls through same-origin routes. Browser clients do not
need direct access to the runtime API port.

Read-back buttons may request planning and synthesis only after a human action. The UI must not
autoplay on page load and must not route read-back through mutation endpoints such as note save,
Panel confirmation, or workspace update.

The read-back UI inspects the `SpeechPlan` before synthesis and renders normalized readable text,
segment locale, provider, voice, cache status, and warnings. It surfaces uncertain mixed-language
plans, skipped code blocks, and missing provider/model warnings before playback. Browser/system
speech synthesis remains outside the default path.
