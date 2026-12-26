#!/usr/bin/env bash
# Shared helpers for the canonical Companion UI operator startup/doctor commands.
#
# This library is sourced by the per-channel wrapper scripts
# (scripts/dev/start_niflheim_ui.sh, scripts/test/start_bifrost_ui.sh,
# scripts/prod/start_midgard_ui.sh and their *_doctor.sh siblings).
#
# It is channel-agnostic: a wrapper sets the CUI_* configuration variables
# below, then calls cui_run_start or cui_run_doctor. Channel identity, vault
# guard, ports, compose project, and serve module are all supplied by the
# wrapper so this library never special-cases a named vault internally.
#
# Required CUI_* configuration (set by the wrapper before calling an entry point):
#   CUI_CHANNEL                 dev|test|prod
#   CUI_DEFAULT_EXPECTED_VAULT_PATTERN  fallback egrep pattern matched against VAULT_ROOT basename
#   CUI_DEFAULT_EXPECTED_VAULT_LABEL    fallback human label for the expected vault
#   CUI_API_PORT                runtime API host port (e.g. 18001)
#   CUI_UI_PORT                 Companion UI host port (e.g. 8111)
#   CUI_COMPOSE_FILES           COMPOSE_FILE value for start_full_system.sh
#   CUI_COMPOSE_PROJECT         COMPOSE_PROJECT_NAME for the channel (e.g. pkm-dev)
#   CUI_SERVE_MODULE            companion_ui.workspace.serve_dev_page | serve_production_page
#
# Optional behaviour flags (default safe):
#   CUI_BIND_LAN=1              bind the UI to 0.0.0.0 for LAN/Tailscale UAT (default: 127.0.0.1)
#   CUI_TARGET_NOTE=<rel-path>  optional note path to verify via /api/companion/workspace
#   CUI_WATCHER_AUTO_EXEC       passthrough to start_full_system.sh (prod wrapper sets 0 by default)
#   CUI_DB_LABEL                expected channel DB name to report (e.g. app_dev/app_test/app)

_CUI_STARTUP_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

# ── repo + python resolution ────────────────────────────────────────────────

cui_repo_root() {
  (cd "${_CUI_STARTUP_LIB_DIR}/../.." && pwd)
}

cui_python_bin() {
  if [ -n "${CUI_PYTHON:-}" ] && [ -x "${CUI_PYTHON}" ]; then
    printf '%s\n' "${CUI_PYTHON}"
    return 0
  fi
  local root
  root="$(cui_repo_root)"
  if [ -x "${root}/.venv/bin/python" ]; then
    printf '%s\n' "${root}/.venv/bin/python"
    return 0
  fi
  if command -v python3.12 >/dev/null 2>&1; then command -v python3.12; return 0; fi
  if command -v python3 >/dev/null 2>&1; then command -v python3; return 0; fi
  if command -v python >/dev/null 2>&1; then command -v python; return 0; fi
  return 1
}

# ── logging ──────────────────────────────────────────────────────────────────

cui_log()  { printf '[companion-ui:%s] %s\n' "${CUI_CHANNEL:-?}" "$*"; }
cui_warn() { printf '[companion-ui:%s] WARN: %s\n' "${CUI_CHANNEL:-?}" "$*" >&2; }
cui_err()  { printf '[companion-ui:%s] ERROR: %s\n' "${CUI_CHANNEL:-?}" "$*" >&2; }
cui_die()  { cui_err "$*"; exit 1; }

cui_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# ── configuration guard ───────────────────────────────────────────────────────

cui_require_config() {
  local missing=""
  local key
  for key in CUI_CHANNEL CUI_EXPECTED_VAULT_PATTERN CUI_EXPECTED_VAULT_LABEL \
             CUI_API_PORT CUI_UI_PORT CUI_COMPOSE_FILES CUI_COMPOSE_PROJECT CUI_SERVE_MODULE; do
    if [ -z "${!key:-}" ]; then
      missing="${missing} ${key}"
    fi
  done
  if [ -n "${missing}" ]; then
    cui_die "wrapper did not set required config:${missing}"
  fi
}

# ── channel env loading + vault guard ─────────────────────────────────────────

# Loads .env.<channel>.local into the environment when present. Uses the repo's
# space-safe Python-based env parser. A missing file is NOT an error: under
# no-vault idle boot (#2005) the stack must come up without a configured vault
# and serve the in-app picker. start_full_system.sh re-loads this file when
# present, so a later-created override still takes effect on the next start.
# Promote a documented channel-scoped vault root (VAULT_ROOT_<CHANNEL>, e.g.
# VAULT_ROOT_TEST / VAULT_ROOT_DEV / VAULT_ROOT_PROD) to the base VAULT_ROOT when
# only the scoped form is set. The guard and start_full_system.sh bind path key
# only on VAULT_ROOT, while the runtime resolver and test-channel tooling honor
# the scoped name — so without this, `make {dev,test}-ui` would idle on a valid
# channel override (#2005). An explicit base VAULT_ROOT always wins (no-op then).
cui_promote_channel_scoped_vault_root() {
  local scoped_name="" scoped_val
  if [ -n "${VAULT_ROOT:-}" ]; then
    scoped_val="${VAULT_ROOT}"
  else
    scoped_name="VAULT_ROOT_$(printf '%s' "${CUI_CHANNEL:-}" | tr '[:lower:]' '[:upper:]')"
    scoped_val="${!scoped_name:-}"
  fi
  [ -n "${scoped_val}" ] || return 0
  printf '%s' "${scoped_val}" | python3 "${_CUI_STARTUP_LIB_DIR}/runtime_env_writer.py" validate-stdin || return $?
  [ -n "${scoped_name}" ] || return 0
  export VAULT_ROOT="${scoped_val}"
  cui_log "using channel-scoped ${scoped_name} as VAULT_ROOT for ${CUI_CHANNEL} ('${scoped_val}')"
}

# The public wrapper supplies only a compatibility fallback.  The private
# channel env file may set CUI_EXPECTED_VAULT_PATTERN and
# CUI_EXPECTED_VAULT_LABEL for its actual vault identity.  Do not let inherited
# shell values win: as with VAULT_ROOT, the channel file is the authority.
cui_apply_private_vault_guard_config() {
  : "${CUI_EXPECTED_VAULT_PATTERN:=${CUI_DEFAULT_EXPECTED_VAULT_PATTERN:-}}"
  : "${CUI_EXPECTED_VAULT_LABEL:=${CUI_DEFAULT_EXPECTED_VAULT_LABEL:-}}"
  export CUI_EXPECTED_VAULT_PATTERN CUI_EXPECTED_VAULT_LABEL
}

cui_load_channel_env() {
  local root env_file deploy_pin_file ollama_model_set
  ollama_model_set="${OLLAMA_MODEL+x}"
  root="$(cui_repo_root)"
  env_file=".env.${CUI_CHANNEL}.local"
  deploy_pin_file="config/deploy/${CUI_CHANNEL}.env"
  # The channel's vault is defined by .env.<channel>.local, never by an ambient
  # VAULT_ROOT in the operator shell. load_env_defaults_file is defaults-only (it
  # will NOT override an already-exported var), so an inherited VAULT_ROOT would
  # otherwise stand in for — or win over — the channel file and mount the wrong
  # vault for the channel (e.g. `VAULT_ROOT=.../Midgard make test-ui`). Clear it
  # up front so the channel file is the sole authority; with no file and nothing
  # to set it, the launcher enters no-vault idle boot (#2005) and serves the
  # in-app picker.
  if [ -n "${VAULT_ROOT:-}" ] || [ -n "${VAULT_HOST_ROOT:-}" ]; then
    cui_warn "ignoring inherited VAULT_ROOT='${VAULT_ROOT:-}' — the ${CUI_CHANNEL} channel vault is defined by ${env_file}, not the ambient shell."
  fi
  unset VAULT_ROOT VAULT_HOST_ROOT CUI_EXPECTED_VAULT_PATTERN CUI_EXPECTED_VAULT_LABEL
  if [ -f "${root}/${env_file}" ]; then
    # shellcheck source=/dev/null
    source "${root}/scripts/lib/load_env_defaults.sh"
    # load_env_defaults_file runs in a subshell for the parser; re-load into this
    # shell by re-sourcing in the repo root so exported keys persist.
    cd "${root}" || cui_die "cannot cd to repo root ${root}"
    load_env_defaults_file "${env_file}" runtime-launcher || return $?
  else
    cui_warn "no ${env_file} in repo root (${root}) — no-vault idle boot; create it from .env.example to pin a ${CUI_CHANNEL} vault."
  fi
  if [ -f "${root}/${deploy_pin_file}" ]; then
    # shellcheck source=/dev/null
    source "${root}/scripts/lib/load_env_defaults.sh"
    cd "${root}" || cui_die "cannot cd to repo root ${root}"
    # Check the pin before loading it, while duplicate declarations are still
    # visible to the same preflight used by the full launcher.
    source "${root}/scripts/lib/instance_state_deployment.sh"
    preflight_instance_state_deployment_legacy_settings "${CUI_CHANNEL}" "${deploy_pin_file}" logical || return $?
    load_env_defaults_file "${deploy_pin_file}" channel-runtime-launcher || return $?
  fi
  # A .env.<channel>.local (or the operator shell) may pin the documented
  # channel-scoped root instead of plain VAULT_ROOT; promote it so the launcher
  # honors it rather than idling (matches the resolver + test tooling).
  cui_promote_channel_scoped_vault_root || return $?
  cui_apply_private_vault_guard_config
  if [ -z "${ollama_model_set}" ] && [ -n "${OLLAMA_MODEL+x}" ]; then
    export _PKM_STARTUP_OLLAMA_MODEL_DEFAULT="${OLLAMA_MODEL}"
    unset OLLAMA_MODEL
  fi
}

# Resolves the channel vault posture. Read-only. Honors no-vault idle boot
# (#2005): an unset VAULT_ROOT is NOT an error — the stack boots and serves the
# in-app vault picker. When a vault IS configured its basename is matched against
# the expected channel vault. A mismatch is FATAL on prod and advisory on
# dev/test: prod binds the operator's real content vault and start_full_system.sh
# runs a write-capable worker against it, so booting prod against the wrong vault
# risks writing it (Codex P1, PR #2652) — fail loud. dev/test bind scratch vaults
# and the active vault is still chosen in-app (VAULT_ROOT is only the initial
# default), so a mismatch there is warn-only.
cui_guard_vault_name() {
  local base base_lc
  if [ -z "${VAULT_ROOT:-}" ]; then
    cui_log "no vault configured (VAULT_ROOT unset) — no-vault idle boot (#2005); open a vault in the ${CUI_CHANNEL} UI to activate."
    return 0
  fi
  base="$(basename "${VAULT_ROOT}")"
  base_lc="$(cui_lower "${base}")"
  if printf '%s' "${base_lc}" | grep -Eq "${CUI_EXPECTED_VAULT_PATTERN}"; then
    cui_log "vault guard OK: resolved vault '${base}' matches expected ${CUI_EXPECTED_VAULT_LABEL}"
    return 0
  fi
  if [ "${CUI_CHANNEL:-}" = "prod" ]; then
    cui_die "vault guard: resolved prod vault '${base}' (VAULT_ROOT=${VAULT_ROOT}) is not ${CUI_EXPECTED_VAULT_LABEL}. Refusing to boot the prod channel against a mismatched vault — its write-capable worker would bind and write it. Fix .env.prod.local, or unset VAULT_ROOT for no-vault idle boot."
  fi
  cui_warn "vault guard advisory: resolved vault '${base}' (VAULT_ROOT=${VAULT_ROOT}) does not look like ${CUI_EXPECTED_VAULT_LABEL}. Continuing — the active vault is selected in-app (VAULT_ROOT is only the initial default)."
}

# ── docker / colima ───────────────────────────────────────────────────────────

# Returns 0 if the Docker daemon is reachable.
cui_docker_ok() {
  command -v docker >/dev/null 2>&1 || return 1
  docker info >/dev/null 2>&1 || return 1
  return 0
}

# ── runtime orchestration ─────────────────────────────────────────────────────

# Single-shot probe of the runtime API /healthz. Read-only. Returns 0 if healthy.
cui_api_healthy_now() {
  curl -fsS --max-time 3 "http://127.0.0.1:${CUI_API_PORT}/healthz" >/dev/null 2>&1
}

cui_api_container_id() {
  docker ps --filter "label=com.docker.compose.project=${CUI_COMPOSE_PROJECT}" \
    --filter "name=api" --format '{{.ID}}' 2>/dev/null | head -n1
}

cui_companion_ui_container_id() {
  docker ps --filter "label=com.docker.compose.project=${CUI_COMPOSE_PROJECT}" \
    --filter "name=companion-ui" --format '{{.ID}}' 2>/dev/null | head -n1
}

cui_container_vault_mount_source() {
  local cid="$1"
  [ -n "${cid}" ] || return 1
  docker inspect "${cid}" \
    --format '{{range .Mounts}}{{if eq .Destination "/app/vault"}}{{.Source}}{{end}}{{end}}' \
    2>/dev/null
}

cui_runtime_vault_matches_env() {
  local cid source
  cid="$(cui_api_container_id)"
  [ -n "${cid}" ] || return 1
  source="$(cui_container_vault_mount_source "${cid}")"
  [ -n "${source}" ] || return 1
  [ "${source}" = "${VAULT_ROOT:-}" ]
}

# Returns 0 only when a running channel API container exists AND has NO /app/vault
# bind mount — the single state a no-vault (picker) launch may warm-skip. A missing
# channel container (e.g. a foreign or stale process answering /healthz on the
# channel port) or a container still bound to a vault must recreate, so the channel
# serves its own idle stack rather than an unrelated runtime or a stale vault (#2005).
cui_runtime_is_idle_channel_container() {
  local cid source
  cid="$(cui_api_container_id)"
  [ -n "${cid}" ] || return 1
  source="$(cui_container_vault_mount_source "${cid}")"
  [ -z "${source}" ]
}

cui_start_runtime() {
  local root _rc _skip_recreate
  root="$(cui_repo_root)"
  # Restarting the UI should not recreate an already-healthy stack. When the
  # runtime API is up, skip the full start_full_system.sh recreate (and its
  # watcher/worker health race). Set CUI_FORCE_RECREATE=1 to force a rebuild,
  # e.g. after changing runtime code or compose config.
  if [ "${CUI_FORCE_RECREATE:-0}" != "1" ] && cui_api_healthy_now; then
    _skip_recreate=0
    if [ -z "${VAULT_ROOT:-}" ]; then
      # No-vault (picker) launch: only warm-skip when THIS channel has a live
      # container with no vault mount. No channel container (a foreign/stale
      # process answering /healthz on the port) or a container still bound to a
      # previous vault must recreate, so `make {dev,test,prod}-ui` serves the
      # channel's own in-app picker, not an unrelated or stale runtime (#2005).
      cui_runtime_is_idle_channel_container && _skip_recreate=1
    elif cui_runtime_vault_matches_env; then
      # Vault configured (all channels alike): only warm-skip when the live
      # container is already bound to exactly that vault. Otherwise recreate so a
      # newly added/changed .env.<channel>.local vault actually takes effect —
      # covers wrong-vault and no-mount containers, not just prod.
      _skip_recreate=1
    fi
    if [ "${_skip_recreate}" = "1" ]; then
      cui_log "runtime API already healthy on port ${CUI_API_PORT} — skipping full stack recreate (set CUI_FORCE_RECREATE=1 to force)"
      return 0
    fi
    cui_warn "runtime API is healthy but bound to a stale/wrong vault mount — recreating ${CUI_COMPOSE_PROJECT}"
  fi
  cui_log "starting runtime API via scripts/start_full_system.sh (project=${CUI_COMPOSE_PROJECT})"
  (
    cd "${root}" || exit 1
    COMPOSE_FILE="${CUI_COMPOSE_FILES}" \
    COMPOSE_PROJECT_NAME="${CUI_COMPOSE_PROJECT}" \
    PKM_ENVIRONMENT="${CUI_CHANNEL}" \
    START_MODE=runtime \
    ${CUI_WATCHER_AUTO_EXEC:+WATCHER_AUTO_EXEC="${CUI_WATCHER_AUTO_EXEC}"} \
    scripts/start_full_system.sh
  ) || {
    _rc=$?
    # start_full_system.sh can exit non-zero even when the stack came up
    # (e.g. its final Python health-check step exits 1 while all containers
    # are actually healthy). Treat this as a warning and let cui_wait_healthz
    # be the authoritative health gate instead of aborting here.
    cui_warn "start_full_system.sh exited non-zero (rc=${_rc}) — checking API health to confirm stack state"
  }
}

cui_compose() {
  local root
  root="$(cui_repo_root)"
  (
    cd "${root}" || exit 1
    COMPOSE_FILE="${CUI_COMPOSE_FILES}" \
    COMPOSE_PROJECT_NAME="${CUI_COMPOSE_PROJECT}" \
    docker compose "$@"
  )
}

# Polls the runtime API /healthz. Read-only. Returns 0 on healthy.
cui_wait_healthz() {
  local url attempts i
  url="http://127.0.0.1:${CUI_API_PORT}/healthz"
  attempts="${CUI_HEALTH_ATTEMPTS:-30}"
  i=1
  while [ "${i}" -le "${attempts}" ]; do
    if curl -fsS --max-time 3 "${url}" >/dev/null 2>&1; then
      cui_log "runtime API healthy at ${url}"
      return 0
    fi
    sleep 2
    i=$((i + 1))
  done
  return 1
}

# Locates the API container for the compose project and lists /app/vault.
# Read-only. Prints a human summary; returns non-zero if mount is missing.
cui_verify_vault_mount() {
  local cid count source
  cid="$(cui_api_container_id)"
  if [ -z "${cid}" ]; then
    cui_warn "no running api container found for project ${CUI_COMPOSE_PROJECT}; cannot confirm /app/vault mount"
    return 1
  fi
  if ! docker exec "${cid}" sh -c 'test -d /app/vault' >/dev/null 2>&1; then
    cui_warn "api container ${cid} has no /app/vault directory; vault mount is missing/stale"
    return 1
  fi
  source="$(cui_container_vault_mount_source "${cid}")"
  if [ -n "${VAULT_ROOT:-}" ] && [ -n "${source}" ] && [ "${source}" != "${VAULT_ROOT}" ]; then
    cui_warn "api container ${cid} /app/vault is mounted from '${source}', expected '${VAULT_ROOT}'"
    return 1
  fi
  count="$(docker exec "${cid}" sh -c 'ls -1 /app/vault 2>/dev/null | wc -l' 2>/dev/null | tr -d '[:space:]')"
  cui_log "vault mount OK: container ${cid} sees /app/vault (source=${source:-unknown}, top-level entries=${count:-0})"
  return 0
}

# ── UI port handling ───────────────────────────────────────────────────────────

# Prints PIDs (one per line) listening on the given TCP port.
cui_port_listener_pids() {
  local port="$1"
  # `|| true` so an empty result (lsof exit 1) does not abort callers under
  # `set -o pipefail`.
  { lsof -nP -iTCP:"${port}" -sTCP:LISTEN -t 2>/dev/null || true; } | sort -u
}

# Returns 0 if the given PID is a Companion UI dev/production server.
cui_pid_is_companion() {
  local pid="$1" cmd
  cmd="$(ps -o command= -p "${pid}" 2>/dev/null || true)"
  printf '%s' "${cmd}" | grep -Eq 'companion_ui\.workspace\.serve_(dev|production)_page'
}

# Frees the UI port ONLY if the listener is a Companion UI server. Never touches
# unrelated processes (SSH, Colima, Docker, etc.) — fails with instructions
# instead.
cui_free_ui_port() {
  local pids pid
  pids="$(cui_port_listener_pids "${CUI_UI_PORT}")"
  if [ -z "${pids}" ]; then
    return 0
  fi
  if [ -n "$(cui_companion_ui_container_id)" ]; then
    cui_log "UI port ${CUI_UI_PORT} is managed by the ${CUI_COMPOSE_PROJECT} companion-ui unit; compose will recreate it"
    return 0
  fi
  for pid in ${pids}; do
    if cui_pid_is_companion "${pid}"; then
      cui_log "replacing stale Companion UI listener on ${CUI_UI_PORT} (pid ${pid})"
      kill "${pid}" 2>/dev/null || true
    else
      cui_die "UI port ${CUI_UI_PORT} is held by a non-Companion process (pid ${pid}: $(ps -o command= -p "${pid}" 2>/dev/null | head -c 120)). Refusing to kill an unrelated process. Free the port manually or choose another UI port."
    fi
  done
  # brief settle so the port is released before bind
  sleep 1
}

# ── network helpers (best effort, read-only) ──────────────────────────────────

cui_lan_ip() {
  local ip
  ip="$(ipconfig getifaddr en0 2>/dev/null || true)"
  if [ -z "${ip}" ]; then ip="$(ipconfig getifaddr en1 2>/dev/null || true)"; fi
  printf '%s' "${ip}"
}

cui_tailscale_ip() {
  command -v tailscale >/dev/null 2>&1 || return 0
  { tailscale ip -4 2>/dev/null || true; } | head -n1
}

# ── Companion UI server ────────────────────────────────────────────────────────

cui_start_ui() {
  local root host log_path
  root="$(cui_repo_root)"
  log_path="${root}/tmp/companion-ui-${CUI_CHANNEL}.log"
  mkdir -p "${root}/tmp"

  if [ "${CUI_BIND_LAN:-0}" = "1" ]; then
    host="0.0.0.0"
    cui_log "binding UI to 0.0.0.0 (LAN/Tailscale UAT explicitly requested)"
  else
    host="127.0.0.1"
    cui_log "binding UI to 127.0.0.1 (loopback default; set CUI_BIND_LAN=1 for LAN/Tailscale UAT)"
  fi

  cui_free_ui_port

  cui_log "recreating managed Companion UI unit (${CUI_SERVE_MODULE}) on ${host}:${CUI_UI_PORT}"
  COMPANION_UI_BIND_HOST="${host}" \
  COMPANION_UI_HOST_PORT="${CUI_UI_PORT}" \
  COMPANION_UI_PORT="${CUI_UI_PORT}" \
  COMPANION_UI_API_BASE_URL="http://api:8000" \
  COMPANION_UI_SERVE_MODULE="${CUI_SERVE_MODULE}" \
  PKM_ENVIRONMENT="${CUI_CHANNEL}" \
  cui_compose up -d --force-recreate companion-ui

  CUI_UI_LOG_PATH="docker compose logs --tail=200 companion-ui (${CUI_COMPOSE_PROJECT})"
  CUI_UI_HOST="${host}"

  # wait for the UI to accept connections
  local i=1
  while [ "${i}" -le 15 ]; do
    if curl -fsS --max-time 3 "http://127.0.0.1:${CUI_UI_PORT}/healthz" >/dev/null 2>&1; then
      cui_log "Companion UI health responding on 127.0.0.1:${CUI_UI_PORT}"
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  cui_warn "Companion UI health did not respond on 127.0.0.1:${CUI_UI_PORT} within timeout; inspect with: ${CUI_UI_LOG_PATH}"
  return 1
}

# ── target note verification (optional, read-only) ────────────────────────────

cui_verify_target_note() {
  local note url
  note="${CUI_TARGET_NOTE:-}"
  [ -n "${note}" ] || return 0
  url="http://127.0.0.1:${CUI_API_PORT}/api/companion/workspace?note_path=$(printf '%s' "${note}" | sed 's/ /%20/g')"
  if curl -fsS --max-time 5 "${url}" >/dev/null 2>&1; then
    cui_log "target note OK: '${note}' is reachable via /api/companion/workspace"
    return 0
  fi
  cui_warn "target note '${note}' could not be loaded via /api/companion/workspace (note may not exist in the ${CUI_CHANNEL} vault)"
  return 1
}

# ── final operator summary ─────────────────────────────────────────────────────

cui_print_summary() {
  local lan ts query
  lan="$(cui_lan_ip)"
  ts="$(cui_tailscale_ip)"
  query=""
  if [ -n "${CUI_TARGET_NOTE:-}" ]; then
    query="?note_path=$(printf '%s' "${CUI_TARGET_NOTE}" | sed 's/ /%20/g')"
  fi
  echo ""
  echo "================ Companion UI (${CUI_CHANNEL}) ready ================"
  echo "  channel     : PKM_ENVIRONMENT=${CUI_CHANNEL}  project=${CUI_COMPOSE_PROJECT}  db=${CUI_DB_LABEL:-derived}"
  echo "  runtime API : http://127.0.0.1:${CUI_API_PORT}/healthz"
  echo "  UI (local)  : http://127.0.0.1:${CUI_UI_PORT}/${query}"
  if [ "${CUI_BIND_LAN:-0}" = "1" ]; then
    [ -n "${lan}" ] && echo "  UI (LAN)    : http://${lan}:${CUI_UI_PORT}/${query}"
    [ -n "${ts}" ]  && echo "  UI (Tailscale): http://${ts}:${CUI_UI_PORT}/${query}"
  else
    echo "  UI bind     : 127.0.0.1 only (set CUI_BIND_LAN=1 for LAN/Tailscale UAT)"
  fi
  echo "  API log     : ${CUI_API_LOG_PATH:-see scripts/start_full_system.sh output / tmp/}"
  echo "  UI log      : ${CUI_UI_LOG_PATH:-tmp/companion-ui-${CUI_CHANNEL}.log}"
  echo "===================================================================="
}

# ── entry points ───────────────────────────────────────────────────────────────

cui_run_start() {
  local root _archive_helper
  cui_log "canonical startup begin"
  cui_load_channel_env || return $?
  cui_require_config
  cui_guard_vault_name
  root="$(cui_repo_root)"
  _archive_helper="${_CUI_STARTUP_LIB_DIR}/heimdal_cold_volume_preflight.sh"
  source "${_archive_helper}"
  heimdal_cold_volume_preflight_effective \
    "${root}" "${CUI_CHANNEL:-}" "${CUI_COMPOSE_PROJECT:-}" "${CUI_COMPOSE_FILES:-}" \
    || return $?
  if ! cui_docker_ok; then
    cui_die "Docker/Colima is not available. Start Docker Desktop or 'colima start', then retry."
  fi
  cui_start_runtime
  if ! cui_wait_healthz; then
    cui_die "runtime API never became healthy at http://127.0.0.1:${CUI_API_PORT}/healthz"
  fi
  cui_verify_vault_mount || cui_warn "continuing despite vault-mount check warning"
  cui_start_ui || cui_warn "Companion UI start reported a warning"
  cui_verify_target_note || true
  cui_print_summary
  cui_log "canonical startup complete"
}

# Read-only diagnostic. Never starts services or mutates vault/runtime state.
# Read-only vault-name posture for the doctor. Echoes one status line for the
# already-resolved VAULT_ROOT and returns non-zero ONLY when the doctor should
# fail: a prod vault-name mismatch (mirrors cui_guard_vault_name, which aborts
# the real prod-ui boot for the same condition). dev/test mismatches stay
# advisory (warn, return 0); an unset VAULT_ROOT is the no-vault idle posture.
# Pure — no docker/curl/env-file side effects — so it is unit-testable directly.
cui_doctor_vault_name_status() {
  local base base_lc
  if [ -z "${VAULT_ROOT:-}" ]; then
    echo "  [info] VAULT_ROOT unset — no-vault idle boot; open a vault in the ${CUI_CHANNEL} UI to activate"
    return 0
  fi
  base="$(basename "${VAULT_ROOT}")"
  base_lc="$(cui_lower "${base}")"
  if printf '%s' "${base_lc}" | grep -Eq "${CUI_EXPECTED_VAULT_PATTERN}"; then
    echo "  [ok]   vault resolves to ${CUI_EXPECTED_VAULT_LABEL} ('${base}')"
    return 0
  fi
  if [ "${CUI_CHANNEL:-}" = "prod" ]; then
    echo "  [fail] prod vault '${base}' is not ${CUI_EXPECTED_VAULT_LABEL} — prod-ui will refuse to boot (fix .env.${CUI_CHANNEL}.local)"
    return 1
  fi
  echo "  [warn] vault '${base}' does not match expected ${CUI_EXPECTED_VAULT_LABEL} (advisory; active vault is selected in-app)"
  return 0
}

cui_run_doctor() {
  local rc=0
  echo "============ Companion UI doctor (${CUI_CHANNEL}) ============"
  echo "  channel: PKM_ENVIRONMENT=${CUI_CHANNEL}  project=${CUI_COMPOSE_PROJECT}  db=${CUI_DB_LABEL:-derived}"

  # 1. Docker / Colima
  if cui_docker_ok; then
    echo "  [ok]   docker/colima reachable"
  else
    echo "  [FAIL] docker/colima unavailable (start Docker Desktop or 'colima start')"
    rc=1
  fi

  # 2. Channel env file + vault resolution (read-only)
  local root env_file
  root="$(cui_repo_root)"
  env_file=".env.${CUI_CHANNEL}.local"
  # Use exactly the same private-side vault and guard-config resolution as the
  # launcher. A doctor must never validate an ambient shell identity instead.
  cui_load_channel_env || return $?
  cui_require_config
  if [ -f "${root}/${env_file}" ]; then
    echo "  [ok]   ${env_file} present"
  else
    echo "  [info] ${env_file} absent — no-vault idle boot (create from .env.example to pin a ${CUI_CHANNEL} vault)"
  fi
  cui_doctor_vault_name_status || rc=1

  # 3. API health (read-only)
  if curl -fsS --max-time 3 "http://127.0.0.1:${CUI_API_PORT}/healthz" >/dev/null 2>&1; then
    echo "  [ok]   runtime API healthy on :${CUI_API_PORT}"
  else
    echo "  [warn] runtime API not healthy on :${CUI_API_PORT} (not started yet?)"
  fi

  # 4. Vault mount (read-only; only if container running)
  if cui_docker_ok; then
    if cui_verify_vault_mount >/dev/null 2>&1; then
      echo "  [ok]   api container sees /app/vault"
    else
      echo "  [warn] api container vault mount missing/stale or container not running"
    fi
  fi

  # 5. UI port occupancy (read-only)
  local pids pid
  pids="$(cui_port_listener_pids "${CUI_UI_PORT}")"
  if [ -z "${pids}" ]; then
    echo "  [ok]   UI port ${CUI_UI_PORT} is free"
  else
    for pid in ${pids}; do
      if cui_pid_is_companion "${pid}"; then
        echo "  [ok]   UI port ${CUI_UI_PORT} held by Companion UI (pid ${pid}, replaceable)"
      else
        echo "  [warn] UI port ${CUI_UI_PORT} held by NON-Companion pid ${pid}: $(ps -o command= -p "${pid}" 2>/dev/null | head -c 80)"
      fi
    done
  fi

  # 6. UI process reachable (read-only)
  if curl -fsS --max-time 3 "http://127.0.0.1:${CUI_UI_PORT}/healthz" >/dev/null 2>&1; then
    echo "  [ok]   Companion UI health responding on :${CUI_UI_PORT}"
  else
    echo "  [info] Companion UI health not responding on :${CUI_UI_PORT} (not started yet?)"
  fi

  # 7. Target note (optional, read-only)
  if [ -n "${CUI_TARGET_NOTE:-}" ]; then
    if curl -fsS --max-time 5 "http://127.0.0.1:${CUI_API_PORT}/api/companion/workspace?note_path=$(printf '%s' "${CUI_TARGET_NOTE}" | sed 's/ /%20/g')" >/dev/null 2>&1; then
      echo "  [ok]   target note '${CUI_TARGET_NOTE}' reachable"
    else
      echo "  [warn] target note '${CUI_TARGET_NOTE}' not reachable"
    fi
  fi

  # 8. Tailscale IP
  local ts
  ts="$(cui_tailscale_ip)"
  if [ -n "${ts}" ]; then
    echo "  [ok]   tailscale IP detected: ${ts}"
  else
    echo "  [info] no tailscale IP detected (LAN-only or tailscale down)"
  fi

  # 9. Channel-specific extra checks (e.g. prod automation-flag safety).
  if declare -f cui_extra_doctor >/dev/null 2>&1; then
    cui_extra_doctor || rc=1
  fi

  echo "============================================================="
  return "${rc}"
}
