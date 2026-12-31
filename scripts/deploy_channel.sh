#!/usr/bin/env bash
set -euo pipefail

# Advisory only: the supervised adapter accepts one exact allowlisted marker,
# never the child command's raw output. Keep the primary stage through recovery.
DEPLOY_FAILURE_STAGE=preflight
PREVIOUS_PIN_SNAPSHOT_FILE=""
PREVIOUS_PIN_SNAPSHOT_TAKEN=0
PREVIOUS_PIN_SNAPSHOT_EXISTED=0
PREVIOUS_PIN_SNAPSHOT_PRESERVE=0
CURRENT_PIN_SNAPSHOT_FILE=""
CURRENT_PIN_SNAPSHOT_TAKEN=0
CURRENT_PIN_SNAPSHOT_EXISTED=0
CURRENT_PIN_SNAPSHOT_PRESERVE=0
# 1 while the installed Compose files can differ from the version that the pin names: from
# their first change, in a deploy or a rollback, until that version's pin is written (#7153).
COMPOSE_FILES_AWAIT_PIN=0
# One bounded reason for the failing step (#6823). source_projection prints its own
# reason marker (native_source_failure); every other stage reports this one, if set.
DEPLOY_FAILURE_REASON=""
# A committed deploy whose remote MCP restore failed still commits: it reports this
# one fixed notice instead of a failure, and its receipt says so (#6823).
DEPLOY_NOTICE=""
REMOTE_MCP_PLAN_FILE=""
REMOTE_MCP_RESTORE_RESULT=""
REMOTE_MCP_RETIRED=0
REMOTE_MCP_PLAN_FRESH=0
deploy_failure_reason() {
  [ -n "${DEPLOY_FAILURE_REASON}" ] || DEPLOY_FAILURE_REASON="${1:-}"
}
deploy_channel_failure_diagnostic() {
  if [ "${1}" -ne 0 ] && [ "${BASH_SUBSHELL}" -eq 0 ]; then
    printf 'YGGDRASIL_DEPLOY_FAILURE_STAGE=%s\n' "${DEPLOY_FAILURE_STAGE}" >&2
    if [ -n "${DEPLOY_FAILURE_REASON}" ] && [ "${DEPLOY_FAILURE_STAGE}" != source_projection ]; then
      printf 'YGGDRASIL_DEPLOY_FAILURE_REASON=%s\n' "${DEPLOY_FAILURE_REASON}" >&2
    fi
    # A failed deploy that retired remote MCP and never restored it says so (#6879): a
    # successful restore, in the deploy or its rollback, removes the kept plan.
    if [ "${REMOTE_MCP_RETIRED}" = 1 ] && [ -n "${channel:-}" ] && \
        [ -s "$(remote_mcp_pending_plan_path 2>/dev/null)" ]; then
      printf 'YGGDRASIL_DEPLOY_NOTICE=%s\n' remote_mcp_restore_failed >&2
    fi
  elif [ "${1}" -eq 0 ] && [ "${BASH_SUBSHELL}" -eq 0 ] && [ -n "${DEPLOY_NOTICE}" ]; then
    printf 'YGGDRASIL_DEPLOY_NOTICE=%s\n' "${DEPLOY_NOTICE}" >&2
  fi
}
deploy_channel_exit() {
  local status="${1:?exit status required}"
  if [ "${COMPOSE_FILES_AWAIT_PIN}" = 1 ] && [ "${BASH_SUBSHELL}" -eq 0 ]; then
    restore_pinned_compose_files || true
  fi
  if [ -n "${PREVIOUS_PIN_SNAPSHOT_FILE:-}" ] && \
      [ "${PREVIOUS_PIN_SNAPSHOT_PRESERVE:-0}" != "1" ]; then
    rm -f -- "${PREVIOUS_PIN_SNAPSHOT_FILE}" >/dev/null 2>&1 || true
  fi
  if [ -n "${CURRENT_PIN_SNAPSHOT_FILE:-}" ] && \
      [ "${CURRENT_PIN_SNAPSHOT_PRESERVE:-0}" != "1" ]; then
    rm -f -- "${CURRENT_PIN_SNAPSHOT_FILE}" >/dev/null 2>&1 || true
  fi
  if [ -n "${REMOTE_MCP_PLAN_FILE:-}" ] && [ "${BASH_SUBSHELL}" -eq 0 ]; then
    rm -f -- "${REMOTE_MCP_PLAN_FILE}" >/dev/null 2>&1 || true
  fi
  # A plan this run captured while the services still ran, and never needed because nothing
  # retired them, must not outlive the run: the owner may stop remote MCP before the next
  # deploy, which must then leave it stopped (#6879).
  if [ "${REMOTE_MCP_PLAN_FRESH}" = 1 ] && [ "${REMOTE_MCP_RETIRED}" != 1 ] && \
      [ "${BASH_SUBSHELL}" -eq 0 ]; then
    clear_remote_mcp_pending_plan >/dev/null 2>&1 || true
  fi
  deploy_channel_failure_diagnostic "${status}"
}
trap 'deploy_channel_exit "$?"' EXIT

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
source "${ROOT}/scripts/lib/deploy_channel_compose.sh"
source "${ROOT}/scripts/lib/instance_state_deployment.sh"
source "${ROOT}/scripts/lib/heimdal_cold_volume_preflight.sh"
PYTHON="${PYTHON:-}"
if [ -z "${PYTHON}" ]; then
  if [ -x "${ROOT}/.venv/bin/python" ]; then
    PYTHON="${ROOT}/.venv/bin/python"
  elif command -v python3.12 >/dev/null 2>&1; then
    PYTHON="$(command -v python3.12)"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON="$(command -v python3)"
  else
    PYTHON="$(command -v python)"
  fi
fi

usage() {
  cat >&2 <<'EOF'
usage:
  scripts/deploy_channel.sh deploy <dev|test|prod> <sha> [--promotion-plan path] [--dry-run] [--ack-forward-only] [--ack-embedding-rebuild-required] [--image-digest sha256:...] [--automatic]
  scripts/deploy_channel.sh rollback <dev|test|prod> [sha] [--dry-run]

Environment:
  DEPLOY_DRY_RUN=1                  print the plan and stop before writes/docker
  DEPLOY_ACK_FORWARD_ONLY=1         PROD-only acknowledgment for forward-only migrations
                                    DEV/TEST classify and record without requiring acknowledgment
  DEPLOY_ACK_EMBEDDING_REBUILD_REQUIRED=1
                                    acknowledge only the embedding-index rebuild transition
  DEPLOY_HEALTH_TIMEOUT_SECONDS=90  health gate timeout
  MVR03_PRINCIPAL_CUTOVER=1         explicitly activate the one-time principal floor/role cutover
  MVR03_PRINCIPAL_LOOPBACK_LISTENER is pinned from config/deploy/<channel>.env (0 or 1)
  MVR06_BACKGROUND_CUTOVER=1        explicitly activate the one-time MVR-06 background-authority floor/role cutover
EOF
}

action="${1:-}"
channel="${2:-}"
target_sha=""

case "${action}" in
  deploy)
    [ "$#" -ge 3 ] || { usage; exit 2; }
    target_sha="${3:-}"
    case "${target_sha}" in
      --*)
        usage
        exit 2
        ;;
    esac
    shift 3
    ;;
  rollback)
    [ "$#" -ge 2 ] || { usage; exit 2; }
    if [ "$#" -ge 3 ] && [[ "${3:-}" != --* ]]; then
      target_sha="${3}"
      shift 3
    else
      shift 2
    fi
    ;;
  *)
    usage
    exit 2
    ;;
esac

dry_run="${DEPLOY_DRY_RUN:-0}"
ack_forward_only="${DEPLOY_ACK_FORWARD_ONLY:-0}"
ack_embedding_rebuild_required="${DEPLOY_ACK_EMBEDDING_REBUILD_REQUIRED:-0}"
automatic=0
activation_scope=full
image_digest=""
promotion_plan=""
promotion_admission_json="{}"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --ack-forward-only) ack_forward_only=1 ;;
    --ack-embedding-rebuild-required) ack_embedding_rebuild_required=1 ;;
    --automatic) automatic=1 ;;
    --activation-scope)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      activation_scope="$2"
      shift
      ;;
    --promotion-plan)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      promotion_plan="$2"
      shift
      ;;
    --image-digest)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      image_digest="$2"
      shift
      ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
  shift
done
case "${activation_scope}" in
  full|text-capture) ;;
  *) echo 'activation scope refused' >&2; exit 78 ;;
esac
# Request scope comes only from argv. Ambient runtime/env-file selectors cannot
# authorize a relaxed BWS deployment, and a lost worker argument fails closed.
DEPLOY_ACTIVATION_SCOPE="${activation_scope}"
export DEPLOY_ACTIVATION_SCOPE
if [ "${activation_scope}" != "${BWS_DEPLOY_ACTIVATION_SCOPE:-full}" ]; then
  echo 'activation scope propagation refused' >&2
  exit 78
fi
if [ "${activation_scope}" = text-capture ] && {
    [ "${action}" != deploy ] || [ "${channel}" = prod ] || [ "${automatic}" != 1 ]; }; then
  echo 'text activation requires an explicit DEV/TEST automatic request' >&2
  exit 78
fi
if [ -n "${image_digest}" ] && ! [[ "${image_digest}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "invalid immutable image digest" >&2
  exit 2
fi
if [ "${automatic}" = "1" ] && { [ "${action}" != "deploy" ] ||
    [ "${channel}" = "prod" ] || [ -z "${image_digest}" ] || [ "${ack_forward_only}" != "0" ]; }; then
  echo "automatic deployment requires a non-production digest and forbids migration acknowledgements" >&2
  exit 78
fi

case "${channel}" in
  dev)
    compose_overlay="docker-compose.dev.yml"
    compose_project="pkm-dev"
    api_port="18001"
    ui_port="8111"
    ;;
  test)
    compose_overlay="docker-compose.test.yml"
    compose_project="pkm-test"
    api_port="18002"
    ui_port="8112"
    ;;
  prod)
    compose_overlay="docker-compose.prod.yml"
    compose_project="pkm-prod"
    api_port="18000"
    ui_port="8113"
    ;;
  *) usage; exit 2 ;;
esac

# Normal production advancement is admitted before temporary state, locks,
# credential access, Docker, pin writes, migration probes or writer stop.
# Rollback and ordinary restart retain their existing separate contracts.
if [ "${action}" = "deploy" ] && [ "${channel}" = "prod" ] && [ "${dry_run}" != "1" ]; then
  if [ -z "${promotion_plan}" ] || [ -z "${image_digest}" ]; then
    echo "production deploy requires an approved promotion plan and the TEST-qualified image digest" >&2
    exit 78
  fi
  promotion_admission_json="$(
    cd "${ROOT}"
    PYTHONPATH="${ROOT}" "${PYTHON}" -m app.release_channels.stable_promotion \
      --plan "${promotion_plan}" --phase deploy --candidate "${target_sha}" --image-digest "${image_digest}"
  )" || exit $?
fi
DEPLOY_PROMOTION_ADMISSION_JSON="${promotion_admission_json}"
export DEPLOY_PROMOTION_ADMISSION_JSON

# Linux BWS deployment can enter only through the supervised host-admitted worker.
# Check before temporary state, pin directories or any Docker command.
if [ -f "/etc/yggdrasil/bws-deploy/${channel}.json" ]; then
  export HOST_SECRET_PROVIDER=bws
fi
if [ "${HOST_SECRET_PROVIDER:-}" = "bws" ]; then
  "${PYTHON}" -m app.ops.postgres_deploy_linux guard "${channel}" || exit $?
fi
if [ "${activation_scope}" = text-capture ]; then
  [ "${HOST_SECRET_PROVIDER:-}" = bws ] || { echo 'text activation requires the native worker' >&2; exit 78; }
fi

# Classify the selected channel before creating temporary state, acquiring the
# mutation lock, reading credentials, or contacting Docker. Dry-run performs no
# deployment mutation and rollback must remain available for previous-good
# recovery when the archive is unavailable.
if [ "${action}" = "deploy" ] && [ "${dry_run}" != "1" ]; then
  heimdal_cold_volume_preflight "${channel}" "${ROOT}" || exit $?
fi

pin_file="${ROOT}/config/deploy/${channel}.env"
previous_pin_file="${ROOT}/config/deploy/${channel}.previous.env"
migration_pending_file="${ROOT}/config/deploy/${channel}.migration-pending.env"
migration_no_baseline_marker="__NO_BASELINE__"
receipt_dir="${ROOT}/ops/deployments"
promotion_dir="${ROOT}/ops/promotions"
image_repository="${APP_IMAGE_REPOSITORY:-ghcr.io/rasmustho/pkm-app}"
health_timeout="${DEPLOY_HEALTH_TIMEOUT_SECONDS:-90}"
CAPTURE_WATCH_CONFIGURED=0

preflight_capture_watch_config() {
  local runtime_env_file="${1:?runtime env file required}"
  local capture_status
  capture_status="$(
    DEPLOY_REPO_ROOT="${ROOT}" RUNTIME_ENV_FILE="${runtime_env_file}" "${PYTHON}" - 2>/dev/null <<'PY'
from pathlib import Path
import os
import sys

sys.path.insert(0, os.environ["DEPLOY_REPO_ROOT"])
from scripts.compose_env import compose_env_value

path = Path(os.environ["RUNTIME_ENV_FILE"])
try:
    path.lstat()
except FileNotFoundError:
    print("disabled")
    raise SystemExit(0)
except OSError:
    print("blocked")
    raise SystemExit(0)

if not path.is_file() or not os.access(path, os.R_OK):
    print("blocked")
    raise SystemExit(0)

try:
    lines = path.read_text(encoding="utf-8").splitlines()
except (OSError, UnicodeError):
    print("blocked")
    raise SystemExit(0)

values = [compose_env_value(line[len("HEIMDAL_CAPTURE_WATCH_DIR="):]) for line in lines
          if line.startswith("HEIMDAL_CAPTURE_WATCH_DIR=")]
if len(values) > 1:
    print("blocked")
elif values and values[0].strip():
    print("configured")
else:
    print("disabled")
PY
  )" || {
    echo "capture-watch config preflight: blocked reason=validation_failed" >&2
    return 78
  }
  case "${capture_status}" in
    configured) CAPTURE_WATCH_CONFIGURED=1 ;;
    disabled) CAPTURE_WATCH_CONFIGURED=0 ;;
    *)
      echo "capture-watch config preflight: blocked reason=invalid_runtime_env" >&2
      return 78
      ;;
  esac
  DEPLOY_CAPTURE_WATCH_CONFIGURED="${CAPTURE_WATCH_CONFIGURED}"
  export DEPLOY_CAPTURE_WATCH_CONFIGURED
  if [ "${HOST_SECRET_PROVIDER:-}" = "bws" ] && \
      [ "${BWS_EXPECTED_CAPTURE_WATCH_CONFIGURED:-invalid}" != "${DEPLOY_CAPTURE_WATCH_CONFIGURED}" ]; then
    echo "capture-watch config preflight: blocked reason=supervisor_selection_mismatch" >&2
    return 78
  fi
}

# Gate Product-channel MARR bindings before creating the channel lock, materializing
# migration files, or preparing host deployment state. Recovery preserves valid
# references and clears invalid optional input through the same Compose helper.
if [ "${channel}" = "dev" ] || [ "${channel}" = "test" ] || [ "${channel}" = "prod" ]; then
  _deploy_channel_resolve_runtime_env_file "${ROOT}" "${channel}" "${pin_file}"
  DEPLOY_FAILURE_STAGE=runtime_identity
  deploy_channel_runtime_identity_preflight \
    "${DEPLOY_CHANNEL_RUNTIME_ENV_FILE}" || exit $?
  DEPLOY_FAILURE_STAGE=model_access
  deploy_channel_model_access_preflight \
    "${DEPLOY_CHANNEL_RUNTIME_ENV_FILE}" \
    "/etc/yggdrasil/model-access/runtime.env" || exit $?
fi
DEPLOY_FAILURE_STAGE=preflight

# Resolve the effective instance-state-init legacy setting before creating the
# channel lock, pin markers, volumes, pulling an image, or touching Compose.
# The ordinary one-shot has no host-side mount/receipt handoff for this input,
# so configured host paths and noncanonical container aliases fail closed.
if [ "${action}" = "deploy" ]; then
  preflight_instance_state_deployment_legacy_settings "${channel}" "${pin_file}" logical || exit $?
fi
for channel_pin in "${pin_file}" "${previous_pin_file}"; do
  if [ -L "${channel_pin}" ] || [ -e "${channel_pin}" ]; then
    [ -f "${channel_pin}" ] && [ ! -L "${channel_pin}" ] || {
      echo "channel pin configuration refused" >&2
      exit 78
    }
  fi
  [ -f "${channel_pin}" ] || continue
  if ! "${PYTHON}" "${ROOT}/scripts/compose_env.py" channel-validate-pin "${channel_pin}"; then
    echo "channel pin configuration refused" >&2
    exit 78
  fi
done
unset channel_pin
deploy_channel_compose_selectors_preflight \
  "${pin_file}" "${DEPLOY_CHANNEL_RUNTIME_ENV_FILE}" || exit $?

# Pin the topology declaration from the governed channel file before the
# shared deployment wrapper runs. Do not inherit an ambient shell value across
# channels: Docker-published dev/test/prod API traffic is not proven loopback
# inside the container, while a future channel may explicitly declare 1.
if [ "${action}" = "deploy" ] && [ "${MVR03_PRINCIPAL_CUTOVER:-0}" = "1" ]; then
  mvr03_principal_loopback_listener="$(_deploy_channel_env_value \
    "${pin_file}" MVR03_PRINCIPAL_LOOPBACK_LISTENER)" || exit 78
  case "${mvr03_principal_loopback_listener}" in
    0|1)
      export MVR03_PRINCIPAL_LOOPBACK_LISTENER="${mvr03_principal_loopback_listener}"
      ;;
    *)
      echo "MVR03_PRINCIPAL_LOOPBACK_LISTENER is missing or invalid for the selected channel" >&2
      exit 78
      ;;
  esac
  unset mvr03_principal_loopback_listener
fi

read_pin() {
  local file="$1"
  [ -f "${file}" ] || return 1
  _deploy_channel_env_value "${file}" APP_IMAGE_TAG
}

read_pin_digest() {
  local file="$1" digest
  digest="$(_deploy_channel_env_value "${file}" APP_IMAGE_DIGEST_SUFFIX)" || return 78
  printf '%s\n' "${digest#@}"
}

write_pin() {
  local file="$1" sha="$2" digest="${3:-}" scope="${4:-full}"
  local tmp_file rc
  tmp_file="$(mktemp "${file}.tmp.XXXXXX")" || return $?
  if [ -f "${file}" ]; then
    "${PYTHON}" "${ROOT}/scripts/compose_env.py" channel-strip-pin "${file}" >"${tmp_file}" || {
      rc=$?
      rm -f -- "${tmp_file}" || true
      return "${rc}"
    }
  fi
  printf 'APP_IMAGE_REPOSITORY=%s\nAPP_IMAGE_TAG=%s\n' "${image_repository}" "${sha}" >>"${tmp_file}" || {
    rc=$?
    rm -f -- "${tmp_file}" || true
    return "${rc}"
  }
  if [ -n "${digest}" ]; then
    printf 'APP_IMAGE_DIGEST_SUFFIX=@%s\n' "${digest}" >>"${tmp_file}" || {
      rc=$?
      rm -f -- "${tmp_file}" || true
      return "${rc}"
    }
  fi
  if [ "${scope}" = text-capture ]; then
    printf 'DEPLOY_ACTIVATION_SCOPE=text-capture\n' >>"${tmp_file}" || return $?
  fi
  mv "${tmp_file}" "${file}" || {
    local rc=$?
    rm -f -- "${tmp_file}"
    return "${rc}"
  }
}

# The repository files that a DEV or TEST Compose call reads from the deploy root (#7153).
# On a supervised host they belong to the pinned version: the pin and these files name the
# same commit. Host tooling (this script and everything else the supervisor runs) changes
# only with a source installation. tests/architecture/test_channel_compose_files.py keeps
# this list complete.
CHANNEL_COMPOSE_FILES=(
  docker-compose.yaml
  docker-compose.dev.yml
  docker-compose.test.yml
  docker-compose.bws.yml
  docker-compose.bws-external.yml
  docker-compose.full-host-vault.yml
  docker-compose.legacy-vault.yml
  docker-compose.test-vault.yml
  docker-compose.scalar-rollback.yml
  config/runtime.defaults.env
  ops/scalar-rollback/nginx.conf
  scripts/postgres_entrypoint.sh
)

# Never PROD, and never a developer checkout: only the supervisor sets this context.
compose_files_follow_version() {
  case "${channel}" in dev|test) ;; *) return 1 ;; esac
  [ "${HOST_SECRET_PROVIDER:-}" = bws ] && [ -n "${BWS_DEPLOY_OPERATION_ID:-}" ]
}

install_version_compose_files() (
  # Make the root's Compose files equal to the files of one commit. Every file is read from
  # Git before the first one changes. A file that the commit does not have is removed, so a
  # version can drop an unused overlay without a source installation first.
  sha="${1:?version sha required}"
  compose_files_follow_version || exit 0
  staging="$(mktemp -d "${pin_file}.compose.XXXXXX")" || exit 1
  trap 'rm -rf -- "${staging}"' EXIT
  git -C "${ROOT}" ls-tree "${sha}" -- "${CHANNEL_COMPOSE_FILES[@]}" >"${staging}/tree" || exit 1
  for path in "${CHANNEL_COMPOSE_FILES[@]}"; do
    # `mv` onto a directory would move the file into it.
    [ ! -d "${ROOT}/${path}" ] || exit 1
    mkdir -p "$(dirname "${staging}/files/${path}")" || exit 1
    mode="$(awk -F '\t' -v path="${path}" '$2 == path { print substr($1, 1, 6) }' "${staging}/tree")" || exit 1
    # The supervisor runs with umask 0077, so set the committed mode explicitly.
    case "${mode}" in
      '') continue ;;
      100644) mode=0644 ;;
      100755) mode=0755 ;;
      *) exit 1 ;;
    esac
    git -C "${ROOT}" show "${sha}:${path}" >"${staging}/files/${path}" || exit 1
    chmod "${mode}" "${staging}/files/${path}" || exit 1
  done
  for path in "${CHANNEL_COMPOSE_FILES[@]}"; do
    if [ ! -f "${staging}/files/${path}" ]; then
      rm -f -- "${ROOT}/${path}" || exit 1
    elif ! cmp -s "${staging}/files/${path}" "${ROOT}/${path}"; then
      mkdir -p "$(dirname "${ROOT}/${path}")" || exit 1
      mv -f -- "${staging}/files/${path}" "${ROOT}/${path}" || exit 1
    fi
  done
)

restore_pinned_compose_files() {
  # The run ended after it changed the Compose files and before it wrote the pin that goes
  # with them. The pin decides: install the files of the version that it names.
  local pinned_sha=""
  COMPOSE_FILES_AWAIT_PIN=0
  compose_files_follow_version && [ -f "${pin_file}" ] || return 0
  if pinned_sha="$(read_pin "${pin_file}")" && [ -n "${pinned_sha}" ] && \
      install_version_compose_files "${pinned_sha}"; then
    echo "Compose files of the pinned version ${pinned_sha} restored" >&2
  else
    echo "restoring the Compose files of the pinned version failed" >&2
    return 1
  fi
}

admit_version_compose_files() {
  # Install and check the target's Compose files just before its pin is written, while every
  # service still runs. The exit handler puts the pinned version's files back if the run ends
  # before the pin is written, on a refusal here or on any later failure.
  local rc=0
  COMPOSE_FILES_AWAIT_PIN=1
  if ! install_version_compose_files "${target_sha}"; then
    rc=78
  elif ! dev_test_environment_env_file_clobber_preflight; then
    rc=90
  elif ! compose config --quiet; then
    rc=78
  fi
  [ "${rc}" -ne 0 ] || return 0
  deploy_failure_reason compose_files_refused
  echo "Compose files of ${target_sha} refused" >&2
  return "${rc}"
}

resolve_target_sha() {
  local sha="$1"
  if [ -n "${sha}" ]; then
    git -C "${ROOT}" rev-parse --verify "${sha}^{commit}" >/dev/null
    git -C "${ROOT}" rev-parse "${sha}^{commit}"
    return 0
  fi
  if [ "${action}" = "rollback" ] && [ -f "${previous_pin_file}" ]; then
    local previous_target
    previous_target="$(read_pin "${previous_pin_file}")" || return 78
    if ! [[ "${previous_target}" =~ ^[0-9a-f]{40}$ ]]; then
      echo "previous channel pin image identity refused" >&2
      return 78
    fi
    printf '%s\n' "${previous_target}"
    return 0
  fi
  if [ "${action}" = "rollback" ] && [ "${dry_run}" = "1" ]; then
    if [ -n "${current_sha}" ]; then
      printf '%s\n' "${current_sha}"
      return 0
    fi
    git -C "${ROOT}" rev-parse HEAD
    return 0
  fi
  echo "target sha is required" >&2
  exit 2
}

MIGRATIONS_CHECKED=0
FORWARD_ONLY_COUNT=0
PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING=0
DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING=0
export DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING
FORWARD_ONLY_MIGRATION_STARTED=0
FORWARD_ONLY_MIGRATION_APPLIED=0
MIGRATION_EXECUTION_STARTED=0
MIGRATION_EXECUTION_APPLIED=0
# This invocation may compensate only a marker it created. A same-target
# retry inherits a marker from an earlier migration attempt whose commit state
# remains ambiguous until that retry reaches a successful migration execution.
MIGRATION_PENDING_MARKER_CREATED=0
MIGRATION_PENDING_ACK=0
migration_materialize_dir="$(mktemp -d "${TMPDIR:-/tmp}/pkm-deploy-migrations.XXXXXX")"
deploy_lock_dir=""
trap 'deploy_channel_exit "$?"; rm -rf "${migration_materialize_dir}"; [ -n "${deploy_lock_dir}" ] && rmdir "${deploy_lock_dir}" 2>/dev/null' EXIT

acquire_channel_mutation_lock() {
  # Serialize the mutation phase (pending-marker + pin writes + compose) per
  # channel. Two concurrent deploys would otherwise race the durable
  # pending-migration marker: the first finisher's cleanup deletes the record
  # the still-running attempt depends on for crash recovery.
  if [ "${HOST_SECRET_PROVIDER:-}" = "bws" ]; then
    # Worker owns/removes the same mkdir lock through durable terminal receipt.
    return 0
  fi
  deploy_lock_dir="${pin_file}.lock"
  if ! mkdir "${deploy_lock_dir}" 2>/dev/null; then
    deploy_lock_dir=""
    echo "channel mutation blocked: another deploy/rollback appears to hold ${pin_file}.lock; remove that directory only after verifying no deploy_channel.sh process is running" >&2
    exit 89
  fi
}

# The lock must cover the mutable-state snapshot as well as writes. Acquiring
# it later would let a slow classifier retain a stale current_sha while another
# invocation completes a deployment, then roll back that newer deployment.
mkdir -p "$(dirname "${pin_file}")"
acquire_channel_mutation_lock
current_sha=""
if [ -f "${pin_file}" ]; then
  current_sha="$(read_pin "${pin_file}")" || exit 78
fi
current_digest="$(read_pin_digest "${pin_file}")" || exit 78
current_activation_scope="$(_deploy_channel_pin_activation_scope "${pin_file}" "${channel}")" || exit $?
target_sha="$(resolve_target_sha "${target_sha}")"
previous_sha=""
if [ "${action}" = "rollback" ] && [ -f "${previous_pin_file}" ]; then
  previous_sha="$(read_pin "${previous_pin_file}")" || exit 78
fi
if [ "${action}" = "rollback" ] && [ "${target_sha}" = "${previous_sha}" ]; then
  image_digest="$(read_pin_digest "${previous_pin_file}")" || exit 78
  activation_scope="$(_deploy_channel_pin_activation_scope "${previous_pin_file}" "${channel}")" || exit $?
fi
# Compose must never inherit an unrelated caller digest, including on rollback.
APP_IMAGE_DIGEST_SUFFIX="${image_digest:+@${image_digest}}"
export APP_IMAGE_DIGEST_SUFFIX
scalar_rollback=0

target_attests_settings_rebind_runtime() {
  local sha="${1:?sha required}"
  local capability_payload=""
  capability_payload="$(
    git -C "${ROOT}" show \
      "${sha}:app/instance/settings_rebind_runtime_capability.json" 2>/dev/null
  )" || return 1
  SETTINGS_REBIND_CAPABILITY_PAYLOAD="${capability_payload}" "${PYTHON}" - <<'PY'
import json
import os

value = json.loads(os.environ["SETTINGS_REBIND_CAPABILITY_PAYLOAD"])
expected = {
    "schema": "agentic-pkm.runtime-capability-attestation.v1",
    "capability": "settings-rebind-runtime-floor",
    "revision": 1,
    "preserves": [
        "settings_rebind.v1",
        "minimum_settings_rebind_runtime=1",
    ],
    "rollbackPosture": "reject-incompatible-writer",
}
if value != expected:
    raise SystemExit("settings rebind runtime capability attestation is invalid")
PY
}

settings_rebind_floor_capability_state() {
  local sha="${1:?sha required}"
  local inspection_rc=0 runtime_payload="" tree_paths=""
  local has_module=0 has_runtime=0 path=""
  # This is deliberately broader than the exact compatibility attestation.
  # Historical SETTINGS-05A candidates could commit the durable floor before
  # the attestation file existed, and abandoned module-only candidates are
  # likewise ambiguous after host-receipt loss. Either runtime surface means
  # absence cannot prove the channel is still pre-floor. A successful tree
  # inspection is required to prove absence; transport/object/read failures
  # are an unknown state, never a pre-floor result.
  if tree_paths="$(
    git -C "${ROOT}" ls-tree -r --name-only "${sha}" -- \
      app/instance/settings_rebind.py app/instance/runtime.py 2>/dev/null
  )"; then
    :
  else
    inspection_rc=$?
    return "${inspection_rc}"
  fi
  while IFS= read -r path; do
    case "${path}" in
      app/instance/settings_rebind.py) has_module=1 ;;
      app/instance/runtime.py) has_runtime=1 ;;
    esac
  done <<< "${tree_paths}"
  if [ "${has_module}" = "1" ]; then
    printf '%s\n' floor-capable
    return 0
  fi
  if [ "${has_runtime}" = "1" ]; then
    if runtime_payload="$(
      git -C "${ROOT}" show "${sha}:app/instance/runtime.py" 2>/dev/null
    )"; then
      :
    else
      inspection_rc=$?
      return "${inspection_rc}"
    fi
    case "${runtime_payload}" in
      *settings-rebind-install-dormant*)
        printf '%s\n' floor-capable
        return 0
        ;;
    esac
  fi
  printf '%s\n' pre-floor
}

read_settings_rebind_floor_phase() {
  local receipt_path
  receipt_path="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/settings-rebind-runtime-floor-${channel}.json"
  [ -e "${receipt_path}" ] || return 1
  "${PYTHON}" - "${receipt_path}" "${channel}" <<'PY'
import json
import os
import stat
import sys

path, channel = sys.argv[1:]
metadata = os.lstat(path)
raw_uid = os.environ.get("INSTANCE_OWNERSHIP_HOST_STATE_UID", os.environ.get("LOCAL_UID"))
raw_gid = os.environ.get("INSTANCE_OWNERSHIP_HOST_STATE_GID", os.environ.get("LOCAL_GID"))
if raw_uid is None and raw_gid is None:
    runtime_uid, runtime_gid = os.geteuid(), os.getegid()
elif (
    raw_uid is None
    or raw_gid is None
    or not raw_uid.isascii()
    or not raw_uid.isdecimal()
    or not raw_gid.isascii()
    or not raw_gid.isdecimal()
):
    raise SystemExit("settings rebind runtime floor identity is invalid")
else:
    uid_text = raw_uid.lstrip("0") or "0"
    gid_text = raw_gid.lstrip("0") or "0"
    if (
        len(uid_text) > 10
        or len(gid_text) > 10
    ):
        raise SystemExit("settings rebind runtime floor identity is out of range")
    runtime_uid, runtime_gid = int(uid_text), int(gid_text)
    if runtime_uid > 4_294_967_294 or runtime_gid > 4_294_967_294:
        raise SystemExit("settings rebind runtime floor identity is out of range")
if os.geteuid() != 0 and (runtime_uid != os.geteuid() or runtime_gid != os.getegid()):
    raise SystemExit("settings rebind runtime floor identity differs from the caller")
runtime_owned = metadata.st_uid == runtime_uid and metadata.st_gid == runtime_gid
legacy_supervisor_owned = (
    os.geteuid() == 0 and metadata.st_uid == 0 and metadata.st_gid == 0
)
if (
    not stat.S_ISREG(metadata.st_mode)
    or not (runtime_owned or legacy_supervisor_owned)
    or stat.S_IMODE(metadata.st_mode) != 0o600
):
    raise SystemExit("settings rebind runtime floor receipt is not private")
with open(path, encoding="utf-8") as handle:
    value = json.load(handle)
expected = {
    "schema",
    "channel",
    "phase",
    "minimum_settings_rebind_runtime",
}
if (
    not isinstance(value, dict)
    or set(value) != expected
    or value.get("schema") != "agentic-pkm.settings-rebind-runtime-floor.v1"
    or value.get("channel") != channel
    or value.get("phase") not in {"pending", "installed"}
    or value.get("minimum_settings_rebind_runtime") != "1"
):
    raise SystemExit("settings rebind runtime floor receipt is invalid")
print(value["phase"])
PY
}

classify_rollback_runtime() {
  local floor_phase=""
  local receipt_path=""
  local current_floor_state="pre-floor" inspection_rc=0 target_floor_state=""
  [ "${action}" = "rollback" ] || return 0
  receipt_path="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/settings-rebind-runtime-floor-${channel}.json"
  if [ -e "${receipt_path}" ]; then
    floor_phase="$(read_settings_rebind_floor_phase)" || return $?
  fi
  if target_attests_settings_rebind_runtime "${target_sha}"; then
    return 0
  fi
  if [ -n "${floor_phase}" ]; then
    if [ "${floor_phase}" = "pending" ]; then
      echo "rollback blocked: settings rebind floor installation is pending; use a compatible roll-forward image" >&2
      return 78
    fi
    scalar_rollback=1
    return 0
  fi
  # Any current or target image with the module/installer may already have
  # committed the registry floor, including historical images from before the
  # exact compatibility attestation existed. Losing its host receipt cannot
  # authorize an older writer: absence is ambiguous, not proof of pre-floor
  # state. The MVR-05 compatibility fallback below is reserved for channels
  # whose current and target images demonstrably both predate SETTINGS-05A.
  if target_floor_state="$(
    settings_rebind_floor_capability_state "${target_sha}"
  )"; then
    :
  else
    inspection_rc=$?
    echo "rollback blocked: settings rebind floor capability inspection failed for target ${target_sha}" >&2
    return "${inspection_rc}"
  fi
  if [ -n "${current_sha}" ]; then
    if current_floor_state="$(
      settings_rebind_floor_capability_state "${current_sha}"
    )"; then
      :
    else
      inspection_rc=$?
      echo "rollback blocked: settings rebind floor capability inspection failed for current ${current_sha}" >&2
      return "${inspection_rc}"
    fi
  fi
  if [ "${target_floor_state}" = "floor-capable" ] || \
    [ "${current_floor_state}" = "floor-capable" ]; then
    echo "rollback blocked: settings rebind runtime floor receipt is absent for an incompatible target; use a compatible roll-forward image" >&2
    return 78
  fi
  if ! git -C "${ROOT}" cat-file -e \
    "${target_sha}:app/instance/mvr05_cutover.py" 2>/dev/null; then
    scalar_rollback=1
  fi
}

prepare_scalar_rollback_environment() {
  if [ -z "${current_sha}" ]; then
    echo "scalar rollback requires a current image for the trusted guard" >&2
    return 78
  fi
  if [ -z "${SCALAR_ROLLBACK_VAULT_BINDING_ID:-}" ]; then
    echo "scalar rollback requires SCALAR_ROLLBACK_VAULT_BINDING_ID" >&2
    return 78
  fi
  case "${SCALAR_ROLLBACK_VAULT_ROOT:-}" in
    /*) ;;
    *)
      echo "scalar rollback requires an absolute SCALAR_ROLLBACK_VAULT_ROOT" >&2
      return 78
      ;;
  esac
  if [ ! -d "${SCALAR_ROLLBACK_VAULT_ROOT}" ]; then
    echo "scalar rollback selected root is not a directory" >&2
    return 78
  fi
  case "${SCALAR_ROLLBACK_HTPASSWD:-}" in
    /*) ;;
    *)
      echo "scalar rollback requires an absolute SCALAR_ROLLBACK_HTPASSWD" >&2
      return 78
      ;;
  esac
  if [ ! -f "${SCALAR_ROLLBACK_HTPASSWD}" ]; then
    echo "scalar rollback gateway credential file is missing" >&2
    return 78
  fi
  if [ ! -s "${SCALAR_ROLLBACK_HTPASSWD}" ] || ! awk '
    /^[^:[:space:]]+:[^[:space:]]+$/ { seen = 1; next }
    { invalid = 1 }
    END { exit (seen && !invalid) ? 0 : 1 }
  ' "${SCALAR_ROLLBACK_HTPASSWD}"; then
    echo "scalar rollback gateway credential file is empty or invalid" >&2
    return 78
  fi
  case "${SCALAR_ROLLBACK_AUTH_NETRC:-}" in
    /*) ;;
    *)
      echo "scalar rollback requires an absolute SCALAR_ROLLBACK_AUTH_NETRC" >&2
      return 78
      ;;
  esac
  if [ ! -f "${SCALAR_ROLLBACK_AUTH_NETRC}" ]; then
    echo "scalar rollback authenticated probe credential file is missing" >&2
    return 78
  fi
  if ! SCALAR_ROLLBACK_AUTH_PROBE_USER="$(
    "${PYTHON}" - \
      "${SCALAR_ROLLBACK_AUTH_NETRC}" \
      "${SCALAR_ROLLBACK_HTPASSWD}" <<'PY'
import netrc
import os
import stat
import sys

netrc_path, htpasswd_path = sys.argv[1:]
if stat.S_IMODE(os.stat(netrc_path).st_mode) & 0o077:
    raise SystemExit(1)
credentials = netrc.netrc(netrc_path).authenticators("127.0.0.1")
if credentials is None:
    raise SystemExit(1)
login, _, password = credentials
if not login or not password:
    raise SystemExit(1)
with open(htpasswd_path, encoding="utf-8") as handle:
    users = {line.split(":", 1)[0] for line in handle if ":" in line}
if login not in users:
    raise SystemExit(1)
print(login)
PY
  )"; then
    echo "scalar rollback authenticated probe credential is invalid or does not match htpasswd" >&2
    return 78
  fi
  MVR01C_SCALAR_ROLLBACK=1
  SCALAR_ROLLBACK_GUARD_IMAGE="${image_repository}:${current_sha}"
  SCALAR_ROLLBACK_PREVIOUS_IMAGE="${image_repository}:${target_sha}"
  PKM_ENVIRONMENT="${channel}"
  SCALAR_ROLLBACK_PORT="${api_port}"
  export MVR01C_SCALAR_ROLLBACK
  export SCALAR_ROLLBACK_GUARD_IMAGE SCALAR_ROLLBACK_PREVIOUS_IMAGE
  export SCALAR_ROLLBACK_VAULT_BINDING_ID SCALAR_ROLLBACK_VAULT_ROOT
  export SCALAR_ROLLBACK_HTPASSWD SCALAR_ROLLBACK_AUTH_NETRC
  export SCALAR_ROLLBACK_AUTH_PROBE_USER
  export PKM_ENVIRONMENT SCALAR_ROLLBACK_PORT
}

read_pending_migration_field() {
  local field="$1"
  [ -f "${migration_pending_file}" ] || return 1
  awk -F= -v field="${field}" '$1 == field { print $2; exit }' "${migration_pending_file}"
}

write_pending_migration() {
  local from_sha="$1" to_sha="$2" tmp_file persisted_from
  persisted_from="${from_sha:-${migration_no_baseline_marker}}"
  tmp_file="$(mktemp "${migration_pending_file}.tmp.XXXXXX")"
  # A first-ever channel deploy has no prior pin; persist the explicit
  # sentinel so a same-target retry can distinguish "from nothing" from a
  # corrupted marker.
  printf 'FROM_SHA=%s\nTARGET_SHA=%s\nACK_FORWARD_ONLY=%s\n' \
    "${persisted_from}" "${to_sha}" "${ack_forward_only}" >"${tmp_file}"
  mv "${tmp_file}" "${migration_pending_file}"
}

list_changed_migrations() {
  # Every materialization step is explicitly guarded: this function's output
  # is consumed as the authoritative migration set, so any git-object or
  # filesystem failure must surface as a nonzero return, never as a silently
  # truncated (or empty) list.
  local from_sha="$1" to_sha="$2"
  local path destination git_paths rc
  if [ -z "${from_sha}" ] || ! git -C "${ROOT}" rev-parse --verify "${from_sha}^{commit}" >/dev/null 2>&1; then
    set +e
    git_paths="$(git -C "${ROOT}" ls-tree -r --name-only "${to_sha}" -- app/alembic/versions)"
    rc=$?
    set -e
    [ "${rc}" -eq 0 ] || return "${rc}"
    while IFS= read -r path; do
      [ -n "${path}" ] && [[ "${path}" = *.py ]] || continue
      destination="${migration_materialize_dir}/${path}"
      mkdir -p "$(dirname "${destination}")" || return 1
      git -C "${ROOT}" show "${to_sha}:${path}" >"${destination}" || return $?
      printf '%s\n' "${destination}"
    done <<<"${git_paths}"
    return 0
  fi
  set +e
  git_paths="$(git -C "${ROOT}" diff --diff-filter=AMCR --name-only "${from_sha}..${to_sha}" -- app/alembic/versions)"
  rc=$?
  set -e
  [ "${rc}" -eq 0 ] || return "${rc}"
  while IFS= read -r path; do
    [ -n "${path}" ] || continue
    destination="${migration_materialize_dir}/${path}"
    mkdir -p "$(dirname "${destination}")" || return 1
    git -C "${ROOT}" show "${to_sha}:${path}" >"${destination}" || return $?
    printf '%s\n' "${destination}"
  done <<<"${git_paths}"
  return 0
}

migration_gate() {
  local from_sha="$1" to_sha="$2" receipt_json forward_count migration_output rc
  local har_raw_pending
  local -a migration_paths
  if [ "${automatic}" = "1" ] && [ "${ack_forward_only}" != "0" ]; then
    echo "automatic deployment refused inherited migration acknowledgement" >&2
    return 78
  fi
  DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING=0
  export DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING
  migration_paths=()
  set +e
  migration_output="$(list_changed_migrations "${from_sha}" "${to_sha}")"
  rc=$?
  set -e
  if [ "${rc}" -ne 0 ]; then
    echo "migration gate blocked: failed to materialize the exact ${from_sha:-<initial>}..${to_sha} migration set from git objects; refusing to classify" >&2
    return "${rc}"
  fi
  while IFS= read -r path; do
    [ -n "${path}" ] && migration_paths+=("${path}")
  done <<<"${migration_output}"
  if [ "${#migration_paths[@]}" -gt 0 ]; then
    receipt_json="$("${PYTHON}" - "$ack_forward_only" "${migration_paths[@]}" <<'PY'
import json
import sys
from pathlib import Path

from app.release_channels.reversibility import check_all_migrations

ack = sys.argv[1] == "1"
paths = [Path(p) for p in sys.argv[2:]]
receipt = check_all_migrations(paths)
receipt["ack_forward_only"] = ack
print(json.dumps(receipt, sort_keys=True))
PY
)"
  else
    receipt_json="$("${PYTHON}" - "$ack_forward_only" <<'PY'
import json
import sys

ack = sys.argv[1] == "1"
print(json.dumps({
    "migrations_checked": 0,
    "reversible": [],
    "forward_only": [],
    "classification_decisions": [],
    "ack_forward_only": ack,
}, sort_keys=True))
PY
)"
  fi || {
    rc=$?
    if [ "${rc}" -eq 42 ]; then
      echo "migration gate blocked before recreate" >&2
    fi
    return "${rc}"
  }
  har_raw_pending="$("${PYTHON}" -c '
import json
import sys

from app.release_channels.reversibility import (
    MigrationMarkerError,
    heimdal_raw_representation_migration_pending,
)

try:
    payload = json.loads(sys.stdin.read())
    pending = heimdal_raw_representation_migration_pending(payload)
except (json.JSONDecodeError, MigrationMarkerError):
    raise SystemExit(2) from None
print("1" if pending else "0")
' <<<"${receipt_json}")" || {
    DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING=0
    export DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING
    echo "migration gate blocked: invalid migration receipt" >&2
    return 1
  }
  forward_count="$("${PYTHON}" -c 'import json,sys; print(len(json.loads(sys.stdin.read())["forward_only"]))' <<<"${receipt_json}")"
  echo "migration gate ok: ${#migration_paths[@]} migration(s), forward_only=${forward_count}"
  MIGRATIONS_CHECKED="${#migration_paths[@]}"
  FORWARD_ONLY_COUNT="${forward_count}"
  MIGRATION_RECEIPT_JSON="${receipt_json}"
  DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING="${har_raw_pending}"
  export MIGRATION_RECEIPT_JSON DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING
  if [ "${HOST_SECRET_PROVIDER:-}" = "bws" ] && \
      [ "${BWS_EXPECTED_RAW_MIGRATION_PENDING:-invalid}" != "${DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING}" ]; then
    echo "migration gate blocked: supervisor consumer selection mismatch" >&2
    return 78
  fi
}

prepare_prod_forward_only_ack() {
  local gate_output gate_rc token token_lines
  if [ "${action}" != "deploy" ] || [ "${channel}" != "prod" ]; then
    return 0
  fi

  # Probe every production deploy: an empty changed-migration delta does not
  # prove the database is at the candidate's head (for example, after restore).
  # The candidate's graph must be used, not whichever image remains in the
  # channel pin. Bind both Compose image selectors to this resolved target for
  # this invocation without writing the pin. Compose may fetch the candidate
  # if it is not cached; token-only mode does not mutate the database or
  # long-lived services. Any pending forward-only migration still requires
  # acknowledgement before a pin, pending marker, runtime mutation, or writer
  # stop.
  set +e
  export DEPLOY_MIGRATION_GATE_TOKEN_ONLY=1
  gate_output="$(
    APP_IMAGE_REPOSITORY="${image_repository}" \
      APP_IMAGE_TAG="${target_sha}" \
      compose run --rm --no-deps -T -e MIGRATION_GATE_TOKEN_ONLY=1 migrate
  )"
  gate_rc=$?
  unset DEPLOY_MIGRATION_GATE_TOKEN_ONLY
  set -e
  if [ "${gate_rc}" -ne 0 ]; then
    echo "production migration token probe failed before writer stop: output=redacted" >&2
    return "${gate_rc}"
  fi
  token_lines="$(printf '%s\n' "${gate_output}" | awk 'NF { count += 1; token = $0 } END { if (count == 1) print token; else exit 1 }')" || {
    echo "production migration token probe returned ambiguous output before writer stop" >&2
    return 78
  }
  token="${token_lines}"
  if [ "${token}" = "prod-migration-no-forward-only-pending.v1" ]; then
    echo "production migration probe accepted: no forward-only migration is pending; acknowledgement not required"
    return 0
  fi
  if [[ ! "${token}" =~ ^prod-migration-ack\.v1:[0-9a-f]{64}$ ]]; then
    echo "production migration token probe returned an invalid decision token before writer stop" >&2
    return 78
  fi
  if [ "${ack_forward_only}" != "1" ]; then
    echo "production forward-only migration is pending; --ack-forward-only is required before writer stop" >&2
    return 42
  fi
  if [ "${MIGRATIONS_CHECKED}" -eq 0 ]; then
    PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING=1
  fi
  PROD_MIGRATION_FORWARD_ONLY_ACK="${token}"
  export PROD_MIGRATION_FORWARD_ONLY_ACK
  echo "production migration token probe accepted: target-bound token ready before writer stop"
}

heimdal_raw_migration_secret_preflight() {
  local rc=0
  if [ "${action}" != "deploy" ]; then
    return 0
  fi

  if [ "${HOST_SECRET_PROVIDER:-}" = "bws" ]; then
    # Also recheck active capture-watch selection when no raw migration is
    # pending. The inherited guard validates the selected scope before mutation.
    (cd "${ROOT}" && "${PYTHON}" -m app.ops.postgres_deploy_linux guard "${channel}") \
      >/dev/null 2>/dev/null || rc=$?
    if [ "${rc}" -ne 0 ]; then
      echo "active secret consumer preflight failed: output=redacted" >&2
      return "${rc}"
    fi
    return 0
  fi

  if [ "${DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING:-0}" != "1" ]; then
    return 0
  fi

  # Resolve and validate the exact migration consumer before any deployment
  # mutation (pin/marker/volume/Docker/writer stop). The later one-shot
  # Compose wrapper resolves it again immediately before Alembic, closing the
  # check/use window without retaining a secret value or temporary handle.
  (
    cd "${ROOT}" || exit 1
    export PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
    exec "${PYTHON}" -m app.ops.host_secret_bootstrap \
      --channel "${channel}" \
      --consumer heimdal-raw-migrate \
      -- /bin/sh -c 'exit 0'
  ) >/dev/null 2>/dev/null || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "migration raw-key preflight failed: output=redacted" >&2
    return "${rc}"
  fi
}

compose() {
  deploy_channel_compose \
    "${ROOT}" \
    "${channel}" \
    "${compose_overlay}" \
    "${compose_project}" \
    "${pin_file}" \
    "$@"
}

ensure_prod_instance_state_volume() {
  if [ "${channel}" != "prod" ]; then
    return 0
  fi
  if docker volume inspect pkm-prod_instance-state >/dev/null 2>&1; then
    return 0
  fi
  docker volume create --label agentic-pkm.surface=instance-state \
    pkm-prod_instance-state >/dev/null
}

# /api/health and the UI take several seconds on a loaded VM; each probe must outlast a
# correct slow answer, while health_timeout still bounds the whole wait.
wait_json_ok() {
  local url="$1" deadline body
  deadline=$((SECONDS + health_timeout))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    if body="$(curl -fsS --max-time 10 "${url}" 2>/dev/null)"; then
      if "${PYTHON}" -c 'import json,sys; data=json.load(sys.stdin); sys.exit(0 if isinstance(data, dict) and data.get("ok") is True else 1)' <<<"${body}"; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

wait_http_success() {
  local url="$1" deadline
  deadline=$((SECONDS + health_timeout))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    if curl -fsS --max-time 10 "${url}" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

wait_json_required_ok() {
  local url="$1" deadline body
  deadline=$((SECONDS + health_timeout))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    if body="$(curl -fsS --max-time 10 "${url}" 2>/dev/null)"; then
      if "${PYTHON}" -c 'import json,sys; data=json.load(sys.stdin); sys.exit(0 if isinstance(data, dict) and data.get("required_ok") is True else 1)' <<<"${body}"; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

wait_json_embedding_rebuild_transition() {
  local url="$1" deadline body
  deadline=$((SECONDS + health_timeout))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    if body="$(curl -fsS --max-time 10 "${url}" 2>/dev/null)"; then
      if "${PYTHON}" -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)

checks = data.get("checks") if isinstance(data, dict) else None
runtime = data.get("runtime") if isinstance(data, dict) else None
required_failures = [
    name
    for name, raw_check in (checks or {}).items()
    if isinstance(raw_check, dict)
    and raw_check.get("required") is True
    and raw_check.get("ok") is not True
]
embedding_check = (checks or {}).get("embedding_index") if isinstance(checks, dict) else None
runtime_failures = [
    name
    for name, raw_status in (runtime or {}).items()
    if not isinstance(raw_status, dict) or raw_status.get("ok") is not True
]
sys.exit(0 if (
    isinstance(data, dict)
    and data.get("required_ok") is False
    and isinstance(checks, dict)
    and all(isinstance(raw_check, dict) for raw_check in checks.values())
    and required_failures == ["embedding_index"]
    and isinstance(embedding_check, dict)
    and embedding_check.get("status") == "rebuild_required"
    and isinstance(runtime, dict)
    and not runtime_failures
) else 1)
' <<<"${body}"; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

wait_product_readiness_usable() {
  local url="$1" deadline body
  deadline=$((SECONDS + health_timeout))
  while [ "${SECONDS}" -lt "${deadline}" ]; do
    if body="$(curl -fsS --max-time 10 "${url}" 2>/dev/null)"; then
      if "${PYTHON}" -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)

product_readiness = data.get("product_readiness") if isinstance(data, dict) else None
sys.exit(0 if (
    isinstance(data, dict)
    and data.get("state") in {"running", "catch_up", "degraded"}
    and isinstance(product_readiness, dict)
    and product_readiness.get("ready") is True
) else 1)
' <<<"${body}"; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

readiness_http_503() {
  local url="$1" status
  status="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "${url}" 2>/dev/null)" || return 1
  [ "${status}" = "503" ]
}

acknowledged_embedding_readiness_failure() {
  wait_json_embedding_rebuild_transition \
    "http://127.0.0.1:${api_port}/api/health" || return 1
  wait_product_readiness_usable \
    "http://127.0.0.1:${api_port}/status" || return 1
}

health_gate() {
  wait_json_ok "http://127.0.0.1:${api_port}/healthz" || return 1
  # Product readiness remains mandatory. An acknowledged cutover may defer a
  # red /readyz only after the exact embedding-only transition is proven and
  # the canonical status snapshot shows no independent readiness failure.
  if ! wait_http_success "http://127.0.0.1:${api_port}/readyz"; then
    if [ "${action}" != "deploy" ] || [ "${ack_embedding_rebuild_required}" != "1" ] \
      || ! readiness_http_503 "http://127.0.0.1:${api_port}/readyz" \
      || ! acknowledged_embedding_readiness_failure; then
      return 1
    fi
  else
    # The acknowledgement is limited to the exact red /readyz embedding
    # transition above. A green /readyz never waives required health.
    wait_json_required_ok "http://127.0.0.1:${api_port}/api/health" || return 1
  fi
  wait_json_ok "http://127.0.0.1:${ui_port}/healthz" || return 1
}

text_activation_gate() {
  wait_json_ok "http://127.0.0.1:${api_port}/healthz" || return 1
  wait_json_ok "http://127.0.0.1:${ui_port}/healthz" || return 1
  local observation
  observation="$(curl -fsS --max-time 10 "http://127.0.0.1:${api_port}/api/health")" || return $?
  "${PYTHON}" -c 'import json,sys; p=json.load(sys.stdin); assert p.get("activation_scope") == "text-capture" and p.get("full_channel_qualified") is False' <<<"${observation}"
}

embedding_provider_preflight_gate() {
  # Explicit embedding sources are authoritative.  Validate them in the
  # recreated API before the channel health gate can report this deployment
  # healthy; LLM_PROVIDER spillover intentionally remains tolerant.
  compose exec -T api python -m app.cli settings validate --json
}

retire_scalar_rollback_services() {
  local service container_ids cid rc=0
  for service in scalar-rollback-gateway scalar-rollback-guard; do
    container_ids="$(
      docker ps -aq \
        --filter "label=com.docker.compose.project=${compose_project}" \
        --filter "label=com.docker.compose.service=${service}"
    )" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      echo "scalar rollback retirement: ${service} lookup failed" >&2
      return "${rc}"
    fi
    while IFS= read -r cid; do
      [ -n "${cid}" ] || continue
      docker rm -f "${cid}" >/dev/null || return $?
    done <<<"${container_ids}"
  done
}

remote_mcp_pending_plan_path() {
  # #6879: the plan of a deploy that retired remote MCP stays on the host until a restore
  # succeeds. A later deploy that finds nothing running then still knows what ran before,
  # even after several failed deploys in a row. The plan names no secret values. Without a
  # state root (no HOME) nothing is kept, and the deploy behaves as before #6879.
  local dir="${REMOTE_MCP_RESTORE_STATE_DIR:-}"
  if [ -z "${dir}" ]; then
    if [ -n "${XDG_STATE_HOME:-}" ]; then
      dir="${XDG_STATE_HOME}/agentic-pkm/remote-mcp-restore"
    elif [ -n "${HOME:-}" ]; then
      dir="${HOME}/.local/state/agentic-pkm/remote-mcp-restore"
    else
      return 0
    fi
  fi
  printf '%s/%s.json\n' "${dir}" "${channel}"
}

persist_remote_mcp_pending_plan() {
  local pending dir staged
  pending="$(remote_mcp_pending_plan_path)" || return $?
  if [ -z "${pending}" ]; then
    echo "remote MCP capture: no state root; the plan is kept for this deploy only" >&2
    return 0
  fi
  dir="$(dirname -- "${pending}")"
  (umask 077 && mkdir -p -- "${dir}") || return $?
  staged="$(mktemp "${dir}/.pending.XXXXXX")" || return $?
  if ! cat -- "${REMOTE_MCP_PLAN_FILE}" >"${staged}" || ! mv -f -- "${staged}" "${pending}"; then
    rm -f -- "${staged}" >/dev/null 2>&1 || true
    return 1
  fi
}

clear_remote_mcp_pending_plan() {
  local pending
  pending="$(remote_mcp_pending_plan_path)" || return $?
  [ -z "${pending}" ] || rm -f -- "${pending}"
}

capture_remote_mcp_services() {
  # #6823: record which remote services are running before the deploy removes them, so the
  # deploy can start exactly those again on the new API. A channel where none runs gets an
  # empty plan, and the restore does nothing there, unless an earlier deploy retired them and
  # never restored them (#6879): then that deploy's plan is carried forward.
  local service container_ids rc=0 running=0 pending
  [ -z "${REMOTE_MCP_PLAN_FILE}" ] || return 0
  for service in remote-ingress remote-mcp remote-consent; do
    container_ids="$(
      docker ps -q \
        --filter "label=com.docker.compose.project=${compose_project}" \
        --filter "label=com.docker.compose.service=${service}" \
        --filter "status=running"
    )" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      echo "remote MCP capture: ${service} lookup failed" >&2
      deploy_failure_reason remote_mcp_capture_failed
      return "${rc}"
    fi
    [ -z "${container_ids}" ] || running=1
  done
  if [ "${running}" != 1 ]; then
    pending="$(remote_mcp_pending_plan_path)" || {
      rc=$?
      deploy_failure_reason remote_mcp_capture_failed
      return "${rc}"
    }
    [ -n "${pending}" ] && [ -s "${pending}" ] || return 0
    REMOTE_MCP_PLAN_FILE="$(mktemp "${TMPDIR:-/tmp}/remote-mcp-plan.XXXXXX")" &&
      cat -- "${pending}" >"${REMOTE_MCP_PLAN_FILE}" || {
      rc=$?
      echo "remote MCP capture: the earlier deploy's plan could not be read" >&2
      deploy_failure_reason remote_mcp_capture_failed
      return "${rc}"
    }
    echo "remote MCP capture: none running; carrying the plan of an earlier deploy that retired them" >&2
    return 0
  fi
  REMOTE_MCP_PLAN_FILE="$(mktemp "${TMPDIR:-/tmp}/remote-mcp-plan.XXXXXX")" || {
    rc=$?
    deploy_failure_reason remote_mcp_capture_failed
    return "${rc}"
  }
  PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON}" -m app.remote_mcp.redeploy \
    capture --project "${compose_project}" --out "${REMOTE_MCP_PLAN_FILE}" >/dev/null || {
    rc=$?
    echo "remote MCP capture failed; nothing was stopped" >&2
    deploy_failure_reason remote_mcp_capture_failed
    return "${rc}"
  }
  persist_remote_mcp_pending_plan || {
    rc=$?
    echo "remote MCP capture: the plan could not be kept on the host; nothing was stopped" >&2
    deploy_failure_reason remote_mcp_capture_failed
    return "${rc}"
  }
  REMOTE_MCP_PLAN_FRESH=1
}

restore_remote_mcp_services() {
  # Start again exactly the remote services capture_remote_mcp_services saw running,
  # re-rendered from the running API. No plan means none was running: nothing to do.
  local rc=0
  [ -n "${REMOTE_MCP_PLAN_FILE}" ] && [ -s "${REMOTE_MCP_PLAN_FILE}" ] || return 0
  PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON}" -m app.remote_mcp.redeploy \
    restore --plan "${REMOTE_MCP_PLAN_FILE}" >/dev/null || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "remote MCP restore failed (status ${rc})" >&2
    REMOTE_MCP_RESTORE_RESULT=failed
  else
    REMOTE_MCP_RESTORE_RESULT=restored
    # Restored: no later deploy needs this plan. A failed removal only means the next
    # deploy restores the same services again, which is harmless.
    clear_remote_mcp_pending_plan >/dev/null 2>&1 || true
  fi
  return "${rc}"
}

restore_remote_mcp_services_after_deploy() {
  # The app deploy is good at this point: a failed remote restore must not roll it back
  # (that would stall the channel over an opt-in surface). It is recorded instead, as a
  # fixed notice in the journal and remote_mcp_restore=failed in the receipt.
  if ! restore_remote_mcp_services; then
    DEPLOY_NOTICE=remote_mcp_restore_failed
  fi
  return 0
}

retire_remote_mcp_services() {
  # ADR-0070 remote MCP (#6692): the opt-in remote services are not part of the managed stack,
  # but the ingress writes captures with the API's authority. Every deploy, rollback or restart
  # removes them first, so none keeps running on an old image past a migration or fence. A
  # deploy that captured them (capture_remote_mcp_services) starts the same ones again on the
  # new API before its receipt (#6823); otherwise the operator re-renders and restarts them.
  local service container_ids cid rc=0
  REMOTE_MCP_RETIRED=1
  for service in remote-mcp remote-consent remote-ingress remote-admin; do
    container_ids="$(
      docker ps -aq \
        --filter "label=com.docker.compose.project=${compose_project}" \
        --filter "label=com.docker.compose.service=${service}"
    )" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      echo "remote MCP retirement: ${service} lookup failed" >&2
      deploy_failure_reason remote_mcp_retire_failed
      return "${rc}"
    fi
    while IFS= read -r cid; do
      [ -n "${cid}" ] || continue
      docker rm -f "${cid}" >/dev/null || {
        rc=$?
        deploy_failure_reason remote_mcp_retire_failed
        return "${rc}"
      }
    done <<<"${container_ids}"
  done
}

recreate_channel_services() {
  local rc=0
  local -a runtime_services=(api worker watcher)
  retire_remote_mcp_services || return $?
  if [ "$(_deploy_channel_pin_activation_scope "${pin_file}" "${channel}")" = text-capture ]; then
    compose stop worker watcher heimdal-capture-watch || return $?
    compose up -d --force-recreate --no-deps api || return $?
    wait_json_ok "http://127.0.0.1:${api_port}/healthz" || return 1
    compose up -d --force-recreate --no-deps companion-ui
    return $?
  fi
  if [ "${scalar_rollback}" = "1" ]; then
    compose stop api worker watcher heimdal-capture-watch companion-ui \
      scalar-rollback-gateway || return $?
    compose up -d --force-recreate \
      scalar-rollback-guard api scalar-rollback-gateway
    return $?
  fi
  if [ "${action}" != "deploy" ]; then
    retire_scalar_rollback_services || return $?
  fi
  if [ "${CAPTURE_WATCH_CONFIGURED}" = "1" ]; then
    runtime_services+=(heimdal-capture-watch)
  else
    compose stop heimdal-capture-watch || return $?
  fi
  if [ "${action}" = "deploy" ] && [ "${ack_embedding_rebuild_required}" = "1" ]; then
    # During an acknowledged embedding-dimension cutover, /readyz must stay red
    # until the governed full rebuild completes. Start the runtime first, prove
    # API liveness, then start the gateway without re-applying its service_healthy
    # dependency. The later live smoke still admits only the sole exact
    # embedding_index=rebuild_required transition; the API container healthcheck
    # remains strict on /readyz throughout.
    compose up -d --force-recreate "${runtime_services[@]}" || rc=$?
    [ "${rc}" -eq 0 ] || return "${rc}"
    wait_json_ok "http://127.0.0.1:${api_port}/healthz" || return 1
    rc=0
    compose up -d --force-recreate --no-deps companion-ui || rc=$?
    [ "${rc}" -eq 0 ] || return "${rc}"
    return 0
  fi

  compose up -d --force-recreate "${runtime_services[@]}" companion-ui
}

pull_channel_images() {
  local -a services=(api worker watcher)
  if [ "${CAPTURE_WATCH_CONFIGURED}" = "1" ]; then
    services+=(heimdal-capture-watch)
  fi
  services+=(companion-ui)
  # One retry (#6878): a registry or network hiccup should not fail a whole deploy.
  if ! compose pull "${services[@]}"; then
    echo "image pull failed; retrying once" >&2
    sleep "${DEPLOY_IMAGE_PULL_RETRY_DELAY_SECONDS:-15}"
    compose pull "${services[@]}"
  fi
}

print_failed_service_log_tails() {
  # #6878: before a rollback recreates them, print the last lines of each channel service's
  # log, so the supervisor can keep them (bounded and redacted) as evidence for this
  # operation. Supervised deploys only by default; this never changes the outcome.
  local lines="${DEPLOY_SERVICE_LOG_TAIL_LINES:-}" service cid
  if [ -z "${lines}" ]; then
    lines=0
    [ -z "${BWS_DEPLOY_OPERATION_ID:-}" ] || lines=40
  fi
  case "${lines}" in ''|*[!0-9]*) return 0 ;; esac
  [ "${lines}" -gt 0 ] || return 0
  [ "${lines}" -le 200 ] || lines=200
  for service in api worker watcher companion-ui; do
    # --all: a crashed, exited container is the one whose log matters most.
    cid="$(compose ps -q --all "${service}" 2>/dev/null | head -n 1)" || cid=""
    [ -n "${cid}" ] || continue
    echo "service log tail: ${service}" >&2
    docker logs --tail "${lines}" "${cid}" 2>&1 | _deploy_channel_whole_word_lines | sed 's/^/  | /' >&2 || true
  done
}

scalar_rollback_gateway_auth_gate() {
  local status body rc=0
  status="$(
    curl --noproxy '*' -sS -o /dev/null -w '%{http_code}' --max-time 3 \
      --user "${SCALAR_ROLLBACK_AUTH_PROBE_USER}:definitely-invalid" \
      "http://127.0.0.1:${api_port}/healthz"
  )" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "scalar rollback gate: authenticated gateway is unreachable" >&2
    return "${rc}"
  fi
  if [ "${status}" != "401" ]; then
    echo "scalar rollback gate: authenticated gateway did not reject invalid credentials (status ${status})" >&2
    return 1
  fi
  rc=0
  body="$(
    curl --noproxy '*' -fsS --max-time 3 \
      --netrc-file "${SCALAR_ROLLBACK_AUTH_NETRC}" \
      "http://127.0.0.1:${api_port}/healthz"
  )" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "scalar rollback gate: provisioned credential cannot authenticate" >&2
    return "${rc}"
  fi
  if ! "${PYTHON}" -c '
import json
import sys

payload = json.load(sys.stdin)
raise SystemExit(0 if isinstance(payload, dict) and payload.get("ok") is True else 1)
' <<<"${body}"; then
    echo "scalar rollback gate: authenticated gateway health response is invalid" >&2
    return 1
  fi
}

scalar_rollback_runtime_gate() {
  local service cid status rc=0
  for service in api scalar-rollback-gateway; do
    cid="$(compose ps -q "${service}")" || rc=$?
    if [ "${rc}" -ne 0 ] || [ -z "${cid}" ]; then
      echo "scalar rollback gate: ${service} container is missing" >&2
      if [ "${rc}" -ne 0 ]; then
        return "${rc}"
      fi
      return 1
    fi
    rc=0
    status="$(
      docker inspect -f \
        '{{if .State.Health}}{{.State.Health.Status}}{{else if .State.Running}}running{{else}}stopped{{end}}' \
        "${cid}" 2>/dev/null
    )" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      echo "scalar rollback gate: ${service} state is unreadable" >&2
      return "${rc}"
    fi
    case "${status}" in
      healthy|running) ;;
      *)
        echo "scalar rollback gate: ${service} is ${status}" >&2
        return 1
        ;;
    esac
  done
  scalar_rollback_gateway_auth_gate
}

apply_changed_migrations() {
  # Rollback migrations are governed separately by rollback-promotion. Running
  # an older target image's `alembic upgrade head` against a newer stamped
  # database would fail before the known-good runtime can be restored.
  if [ "${action}" != "deploy" ] || { [ "${MIGRATIONS_CHECKED}" -eq 0 ] && \
      [ "${PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING}" != "1" ]; }; then
    return 0
  fi

  # A pre-cutover producer blocked on the migration's table lock must not be
  # allowed to resume after commit and create a legacy-only row. Drain every
  # runtime writer before Alembic takes its snapshot, then run the one-shot
  # migration authority explicitly before any target runtime is recreated.
  retire_remote_mcp_services || return $?
  compose stop api worker watcher heimdal-capture-watch companion-ui || return $?
  MIGRATION_EXECUTION_STARTED=1
  if [ "${FORWARD_ONLY_COUNT}" -gt 0 ] || \
      [ "${PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING}" = "1" ]; then
    # From this point a nonzero Docker result is ambiguous: Alembic may have
    # committed before the client lost the container result. Fail closed by
    # retaining the schema-compatible target unless unchanged DB revision is
    # proven by the governed recovery workflow.
    FORWARD_ONLY_MIGRATION_STARTED=1
  fi
  compose up --abort-on-container-exit --exit-code-from migrate --force-recreate migrate || return $?
  MIGRATION_EXECUTION_APPLIED=1
  if [ "${FORWARD_ONLY_COUNT}" -gt 0 ] || \
      [ "${PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING}" = "1" ]; then
    FORWARD_ONLY_MIGRATION_APPLIED=1
  fi
  rm -f "${migration_pending_file}"
}

rollback_runtime_complete_gate() {
  local rows service result state health
  local scope
  local -a runtime_services=(api worker watcher)
  scope="$(_deploy_channel_pin_activation_scope "${pin_file}" "${channel}")" || return $?
  if [ "${scope}" = text-capture ]; then
    runtime_services=(api companion-ui)
  fi
  rows="$(compose ps --all --format json)" || return $?
  for service in "${runtime_services[@]}"; do
    result="$(ROLLBACK_RUNTIME_ROWS="${rows}" ROLLBACK_RUNTIME_SERVICE="${service}" "${PYTHON}" -c '
import json, os
raw = os.environ["ROLLBACK_RUNTIME_ROWS"]
try:
    rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines() if line]
except Exception:
    raise SystemExit(1)
for row in rows:
    if isinstance(row, dict) and row.get("Service") == os.environ["ROLLBACK_RUNTIME_SERVICE"]:
        print(str(row.get("State", "")) + "\t" + str(row.get("Health", "")))
        raise SystemExit(0)
raise SystemExit(1)
')" || return 1
    IFS=$'\t' read -r state health <<<"${result}"
    [ "${state}" = "running" ] || return 1
    if [ "${scope}" = full ]; then
      case "${health}" in
        healthy|running|'') ;;
        *) return 1 ;;
      esac
    fi
  done
  if [ "${scope}" = text-capture ]; then
    ROLLBACK_RUNTIME_ROWS="${rows}" "${PYTHON}" -c '
import json, os
raw = os.environ["ROLLBACK_RUNTIME_ROWS"]
rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines() if line]
assert not any(row.get("Service") in {"worker", "watcher", "heimdal-capture-watch"} and row.get("State") == "running" for row in rows)
' || return $?
    text_activation_gate || return $?
  fi
}

rollback_runtime_complete_wait() {
  # Freshly recreated services report health "starting" until their first healthcheck.
  # Poll within the deploy's health budget instead of judging one early snapshot (#6879).
  local deadline=$((SECONDS + ${health_timeout:-60}))
  while :; do
    rollback_runtime_complete_gate && return 0
    [ "${SECONDS}" -lt "${deadline}" ] || return 1
    sleep 2
  done
}

rollback_failed_startup() {
  local reason="$1" original_status="$2" forward_only_count="0"
  local current_floor_state="" inspection_rc=0 target_floor_state=""
  print_failed_service_log_tails || true
  if [ "${NATIVE_SOURCE_QUIESCENT:-1}" != 1 ]; then
    echo 'native source producer quiescence is unproven; retaining target pin and pending operation without restarting runtime writers' >&2
    return 0
  fi
  if [ "${scalar_rollback}" = "1" ]; then
    echo "${reason} (status ${original_status}); retaining the current guard pin and scalar rollback target for a fail-closed retry" >&2
    return 0
  fi
  if [ -n "${MIGRATION_RECEIPT_JSON:-}" ]; then
    forward_only_count="$("${PYTHON}" -c 'import json,os; print(len(json.loads(os.environ["MIGRATION_RECEIPT_JSON"]).get("forward_only", [])))' 2>/dev/null || printf 'unknown')"
  fi
  if [ "${MIGRATION_EXECUTION_STARTED}" = "1" ]; then
    if [ "${forward_only_count}" = "0" ] && \
        [ "${FORWARD_ONLY_MIGRATION_STARTED}" != "1" ]; then
      if [ "${MIGRATION_EXECUTION_APPLIED}" = "1" ]; then
        echo "${reason} (status ${original_status}); reversible migration(s) were applied but are not reversed by the deploy hot path; the target pin is retained until rollback-promotion proves and executes the governed reversal" >&2
      else
        echo "${reason} (status ${original_status}); reversible migration execution started and its commit state is ambiguous; the target pin is retained until database revision is reconciled" >&2
      fi
      return 0
    fi
    if [ "${FORWARD_ONLY_MIGRATION_APPLIED}" = "1" ]; then
      echo "${reason} (status ${original_status}); forward-only migration(s) are not auto-reversed; they were applied, so the target pin is retained for a compatible forward fix instead of restoring a potentially schema-incompatible previous image" >&2
    else
      echo "${reason} (status ${original_status}); forward-only migration execution started and its commit state is ambiguous; the target pin is retained until unchanged database revision is proven or a compatible forward fix is applied" >&2
    fi
    return 0
  fi
  if [ "${PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING}" = "1" ]; then
    echo "${reason} (status ${original_status}); retaining the target pin and same-target forward-only migration marker for explicit retry" >&2
    return 0
  fi
  if [ -n "${current_sha}" ] && \
    ! target_attests_settings_rebind_runtime "${current_sha}"; then
    local settings_rebind_floor_phase="" settings_rebind_receipt_path=""
    if current_floor_state="$(
      settings_rebind_floor_capability_state "${current_sha}"
    )"; then
      :
    else
      inspection_rc=$?
      echo "${reason} (status ${original_status}); settings rebind floor capability inspection failed for the previous pin (status ${inspection_rc}), retaining the target pin" >&2
      return 0
    fi
    if target_floor_state="$(
      settings_rebind_floor_capability_state "${target_sha}"
    )"; then
      :
    else
      inspection_rc=$?
      echo "${reason} (status ${original_status}); settings rebind floor capability inspection failed for the target (status ${inspection_rc}), retaining the target pin" >&2
      return 0
    fi
    if [ "${current_floor_state}" = "pre-floor" ] && \
      [ "${target_floor_state}" = "pre-floor" ]; then
      :
    else
      settings_rebind_receipt_path="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/settings-rebind-runtime-floor-${channel}.json"
      if [ ! -e "${settings_rebind_receipt_path}" ]; then
        echo "${reason} (status ${original_status}); settings rebind floor receipt is absent, retaining the compatible target pin instead of restarting an older writer" >&2
        return 0
      fi
      settings_rebind_floor_phase="$(read_settings_rebind_floor_phase)" || {
        echo "${reason} (status ${original_status}); settings rebind floor receipt is invalid, retaining the compatible target pin" >&2
        return 0
      }
      echo "${reason} (status ${original_status}); settings rebind floor is ${settings_rebind_floor_phase}, retaining the compatible target pin instead of restarting an older writer" >&2
      return 0
    fi
  fi
  if [ -n "${current_sha}" ]; then
    echo "${reason} (status ${original_status}); attempting rollback to previous pin" >&2
    COMPOSE_FILES_AWAIT_PIN=1
    if ! install_version_compose_files "${current_sha}"; then
      echo "rollback Compose file restore failed for previous pin ${current_sha}; retaining the target pin" >&2
      return 0
    fi
    if ! write_pin "${pin_file}" "${current_sha}" "${current_digest}" "${current_activation_scope}"; then
      echo "rollback pin restore failed for previous pin ${current_sha}" >&2
      return 0
    fi
    COMPOSE_FILES_AWAIT_PIN=0
    APP_IMAGE_DIGEST_SUFFIX="${current_digest:+@${current_digest}}"
    export APP_IMAGE_DIGEST_SUFFIX
    if [ "${action}" = "deploy" ] && \
        [ "${MIGRATION_PENDING_MARKER_CREATED}" = "1" ]; then
      # Only a deploy attempt that never started migration execution may clear
      # the marker it created (and only after the pin restore proved
      # effective). A same-target retry must retain the prior attempt's
      # durable record of an ambiguous migration state.
      rm -f "${migration_pending_file}"
    fi
    # Use the same recovery rule as explicit rollback: keep valid references,
    # with legacy empty bindings only for missing/invalid optional input.
    # The recreate below retires remote MCP in its subshell; record that here (#6879).
    REMOTE_MCP_RETIRED=1
    if ! (
      action=rollback
      MVR01C_SCALAR_ROLLBACK=0 INSTANCE_STATE_LEGACY_ROLLBACK=1 \
        recreate_channel_services
    ); then
      echo "rollback recreate failed for previous pin ${current_sha}" >&2
    else
      if ! rollback_runtime_complete_wait; then
        echo "rollback runtime incomplete for previous pin ${current_sha}; retaining pending operation" >&2
      elif ! (restore_remote_mcp_services); then
        # Subshell: the original failure keeps its own reason. The kept plan lets the next
        # deploy restore them, and the exit notice says they are down (#6879).
        echo "remote MCP services were not restored after rollback to ${current_sha}" >&2
      fi
    fi
  else
    echo "${reason} (status ${original_status}); rollback unavailable because no previous pin was recorded; retaining the no-baseline migration marker for same-target retry" >&2
  fi
}

native_source_container_quiescence() {
  # Revalidate the still-held lock/current journal/target/API context before
  # terminating anything. Derived Docker names/labels do not grant authority.
  "${PYTHON}" -m app.ops.postgres_deploy_linux guard "${channel}" || return $?
  PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON}" -c '
import sys
from app.ops.native_source_bootstrap import quiesce_owned_container
raise SystemExit(0 if quiesce_owned_container(*sys.argv[1:]) else 78)
' "${channel}" "$1" "${BWS_DEPLOY_OPERATION_ID}" "${target_sha}" >/dev/null 2>&1
}

native_source_terminal_cleanup() {
  PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON}" -c '
import sys
from app.ops.postgres_deploy_linux import record_source_terminal
try:
    status = record_source_terminal(sys.argv[1], sys.argv[2], int(sys.argv[3]))
except Exception:
    raise SystemExit(78) from None
raise SystemExit(status)
' "${channel}" "$1" "$2" >/dev/null 2>&1
}

restore_pre_migration_deploy_pin() {
  if [ -n "${current_sha}" ]; then
    COMPOSE_FILES_AWAIT_PIN=1
    install_version_compose_files "${current_sha}" || return $?
  fi
  if [ "${CURRENT_PIN_SNAPSHOT_TAKEN}" = "1" ]; then
    if [ "${CURRENT_PIN_SNAPSHOT_EXISTED}" = "1" ]; then
      [ -n "${CURRENT_PIN_SNAPSHOT_FILE}" ] && \
        [ -f "${CURRENT_PIN_SNAPSHOT_FILE}" ] || return 1
      mv -f -- "${CURRENT_PIN_SNAPSHOT_FILE}" "${pin_file}" || return $?
      CURRENT_PIN_SNAPSHOT_FILE=""
    else
      rm -f -- "${pin_file}" || return $?
    fi
    CURRENT_PIN_SNAPSHOT_TAKEN=0
    COMPOSE_FILES_AWAIT_PIN=0
  else
    return 78
  fi
  if [ "${PREVIOUS_PIN_SNAPSHOT_TAKEN}" = "1" ]; then
    if [ "${PREVIOUS_PIN_SNAPSHOT_EXISTED}" = "1" ]; then
      [ -n "${PREVIOUS_PIN_SNAPSHOT_FILE}" ] && \
        [ -f "${PREVIOUS_PIN_SNAPSHOT_FILE}" ] || return 1
      mv -f -- "${PREVIOUS_PIN_SNAPSHOT_FILE}" "${previous_pin_file}" || return $?
      PREVIOUS_PIN_SNAPSHOT_FILE=""
    else
      rm -f -- "${previous_pin_file}" || return $?
    fi
    PREVIOUS_PIN_SNAPSHOT_TAKEN=0
  fi
  if [ "${MIGRATION_PENDING_MARKER_CREATED}" = "1" ]; then
    rm -f "${migration_pending_file}" || return $?
    MIGRATION_PENDING_MARKER_CREATED=0
  fi
}

snapshot_previous_pin_before_deploy() {
  local snapshot_file="" current_snapshot_file=""
  [ "${PREVIOUS_PIN_SNAPSHOT_TAKEN}" = "0" ] || return 78
  [ "${CURRENT_PIN_SNAPSHOT_TAKEN}" = "0" ] || return 78
  CURRENT_PIN_SNAPSHOT_TAKEN=1
  if [ -L "${pin_file}" ] || [ -e "${pin_file}" ]; then
    [ -f "${pin_file}" ] && [ ! -L "${pin_file}" ] || return 78
    current_snapshot_file="$(mktemp "${pin_file}.preflight.XXXXXX")" || {
      local rc=$?
      CURRENT_PIN_SNAPSHOT_TAKEN=0
      return "${rc}"
    }
    if ! cp -p "${pin_file}" "${current_snapshot_file}"; then
      rm -f -- "${current_snapshot_file}" || true
      CURRENT_PIN_SNAPSHOT_TAKEN=0
      return 1
    fi
    CURRENT_PIN_SNAPSHOT_EXISTED=1
    CURRENT_PIN_SNAPSHOT_FILE="${current_snapshot_file}"
  fi
  PREVIOUS_PIN_SNAPSHOT_TAKEN=1
  if [ -L "${previous_pin_file}" ] || [ -e "${previous_pin_file}" ]; then
    [ -f "${previous_pin_file}" ] && [ ! -L "${previous_pin_file}" ] || return 78
    snapshot_file="$(mktemp "${previous_pin_file}.preflight.XXXXXX")" || return $?
    if ! cp -p "${previous_pin_file}" "${snapshot_file}"; then
      rm -f -- "${snapshot_file}" || true
      PREVIOUS_PIN_SNAPSHOT_TAKEN=0
      return 1
    fi
    PREVIOUS_PIN_SNAPSHOT_EXISTED=1
    PREVIOUS_PIN_SNAPSHOT_FILE="${snapshot_file}"
  fi
}

native_source_failure() {
  printf 'YGGDRASIL_DEPLOY_FAILURE_REASON=%s\n' "$1" >&2
}

native_source_embedding_preflight_gate() {
  [ "${activation_scope}" != text-capture ] || return 0
  if [ "${HOST_SECRET_PROVIDER:-}" != bws ] || [ "${action}" != deploy ]; then
    NATIVE_SOURCE_EMBEDDING_PREFLIGHT_READY=1
    return 0
  fi

  local operation="${BWS_DEPLOY_OPERATION_ID:-}" identity_json identity_result guard_refusal_file
  local provider="" model="" identity_command probe_command probe_status=0 probe_reason service_ready=0 attempt compose_status=0
  [[ "${operation}" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || { native_source_failure embedding_context_invalid; return 78; }
  [ "${BWS_DEPLOY_TARGET_REVISION:-}" = "${target_sha}" ] || { native_source_failure embedding_context_invalid; return 78; }
  [ -n "${HOST_SECRET_RUNTIME_ENV_FILE_API:-}" ] && \
    [ -f "${HOST_SECRET_RUNTIME_ENV_FILE_API}" ] && \
    [ -r "${HOST_SECRET_RUNTIME_ENV_FILE_API}" ] || { native_source_failure embedding_context_invalid; return 78; }

  identity_command='import json; from app.components.llm.router import LLMRouter, LLMTaskIntent; route = LLMRouter().route(LLMTaskIntent(task_kind="embed", strict_identity_required=True)); identity = route.embedding_identity; assert identity is not None; print(json.dumps({"contract": "native-source-embedding-identity.v1", "provider": identity.provider, "model": identity.model}, separators=(",", ":")))'
  guard_refusal_file="$(umask 077; mktemp "${TMPDIR:-/tmp}/native-embedding-guard.XXXXXX")" || {
    native_source_failure embedding_identity_unavailable
    return 78
  }
  identity_json="$(DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSAL_FILE="${guard_refusal_file}"
    DEPLOY_NATIVE_SOURCE_EMBEDDING_IDENTITY_OUTPUT=1 \
      compose run --rm --no-deps -T --entrypoint python api -c "${identity_command}" 2>/dev/null)" || {
    if [ -s "${guard_refusal_file}" ]; then
      native_source_failure embedding_guard_refused
    else
      native_source_failure embedding_identity_unavailable
    fi
    rm -f -- "${guard_refusal_file}"
    return 78
  }
  rm -f -- "${guard_refusal_file}"
  identity_result="$(
    NATIVE_SOURCE_EMBEDDING_IDENTITY_JSON="${identity_json}" "${PYTHON}" - 2>/dev/null <<'PY'
import json
import os
import re
import sys

try:
    payload = json.loads(os.environ["NATIVE_SOURCE_EMBEDDING_IDENTITY_JSON"])
except (KeyError, json.JSONDecodeError):
    raise SystemExit(78) from None
if not isinstance(payload, dict) or set(payload) != {"provider", "model"}:
    raise SystemExit(78)
provider, model = payload.get("provider"), payload.get("model")
if not isinstance(provider, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", provider) is None:
    raise SystemExit(78)
if provider != "ollama":
    print("skip")
    raise SystemExit(0)
if not isinstance(model, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model) is None:
    raise SystemExit(78)
print("ollama\t" + model)
PY
  )" || {
    native_source_failure embedding_identity_invalid
    return 78
  }
  if [ "${identity_result}" = "skip" ]; then
    NATIVE_SOURCE_EMBEDDING_PREFLIGHT_READY=1
    return 0
  fi
  IFS=$'\t' read -r provider model <<<"${identity_result}"
  [ "${provider}" = "ollama" ] && [ -n "${model}" ] || { native_source_failure embedding_identity_invalid; return 78; }

  compose up -d --no-deps ollama >/dev/null 2>&1 || {
    compose_status=$?
    if [ "${compose_status}" = 120 ] && [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
      native_source_failure embedding_guard_refused
    else
      native_source_failure embedding_service_unavailable
    fi
    return 78
  }
  for ((attempt = 0; attempt < 30; attempt++)); do
    if compose exec -T ollama ollama list >/dev/null 2>&1; then
      service_ready=1
      break
    else
      compose_status=$?
      if [ "${compose_status}" = 120 ] && [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
        native_source_failure embedding_guard_refused
        return 78
      fi
    fi
    sleep 2
  done
  if [ "${service_ready}" != "1" ]; then
    native_source_failure embedding_service_not_ready
    return 78
  fi
  if compose exec -T ollama ollama show "${model}" >/dev/null 2>&1; then
    :
  else
    compose_status=$?
    if [ "${compose_status}" = 120 ] && [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
      native_source_failure embedding_guard_refused
      return 78
    fi
    if compose exec -T ollama ollama pull "${model}" >/dev/null 2>&1; then
      :
    else
      compose_status=$?
      if [ "${compose_status}" = 120 ] && [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
        native_source_failure embedding_guard_refused
      else
        native_source_failure embedding_model_unavailable
      fi
      return 78
    fi
  fi
  if compose exec -T ollama ollama show "${model}" >/dev/null 2>&1; then
    :
  else
    compose_status=$?
    if [ "${compose_status}" = 120 ] && [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
      native_source_failure embedding_guard_refused
    else
      native_source_failure embedding_model_not_ready
    fi
    return 78
  fi

  # Only fixed process statuses cross the private child boundary. Retain the
  # first failure if closing an already-failed client also fails.
  probe_command=$'import os\nclient = None\nstatus = 0\nphase = 114\ntry:\n    from app.components.llm.fabric import get_product_embedding_client, RemoteEmbeddingIdentityError, RemoteEmbeddingVectorError\n    try:\n        from app.components.llm.fabric import RemoteEmbeddingExecutorBusyError\n    except ImportError:\n        RemoteEmbeddingExecutorBusyError = ()\n    client = get_product_embedding_client()\n    identity = client.identity\n    actual = (identity.provider, identity.model)\n    dimension = identity.dim\n    expected = (os.environ.get("NATIVE_SOURCE_EXPECTED_EMBEDDING_PROVIDER"), os.environ.get("NATIVE_SOURCE_EXPECTED_EMBEDDING_MODEL"))\n    if actual != expected:\n        status = 115\n    else:\n        phase = 116\n        vector = client.embed_text("Yggdrasil deployment preflight")\n        phase = 117\n        if not isinstance(vector, (list, tuple)) or len(vector) != dimension:\n            status = 117\nexcept Exception as exc:\n    status = phase\n    if phase == 116 and isinstance(exc, RemoteEmbeddingIdentityError):\n        status = 115\n    elif phase == 116 and isinstance(exc, RemoteEmbeddingVectorError):\n        status = 117\n    elif phase == 116 and isinstance(exc, RemoteEmbeddingExecutorBusyError):\n        status = 121\nfinally:\n    if client is not None:\n        try:\n            close = getattr(client, "close_for_preflight", None)\n            if not callable(close):\n                close = getattr(client, "close", None)\n            if callable(close):\n                close()\n        except Exception:\n            if status == 0:\n                status = 118\nraise SystemExit(status)'
  compose run --rm --no-deps -T \
      -e "NATIVE_SOURCE_EXPECTED_EMBEDDING_PROVIDER=${provider}" \
      -e "NATIVE_SOURCE_EXPECTED_EMBEDDING_MODEL=${model}" \
      --entrypoint python api -c "${probe_command}" >/dev/null 2>&1 || probe_status=$?
  if [ "${probe_status}" != 0 ]; then
    case "${probe_status}" in
      120)
        if [ "${DEPLOY_CHANNEL_COMPOSE_GUARD_REFUSED:-0}" = "1" ]; then
          probe_reason=embedding_guard_refused
        else
          probe_reason=embedding_probe_failed
        fi
        ;;
      114) probe_reason=embedding_probe_client_failed ;;
      115) probe_reason=embedding_probe_identity_mismatch ;;
      116) probe_reason=embedding_probe_generation_failed ;;
      117) probe_reason=embedding_probe_vector_invalid ;;
      118) probe_reason=embedding_probe_cleanup_failed ;;
      121) probe_reason=embedding_probe_executor_busy ;;
      *) probe_reason=embedding_probe_failed ;;
    esac
    native_source_failure "${probe_reason}"
    return 78
  fi

  NATIVE_SOURCE_EMBEDDING_PREFLIGHT_READY=1
}

native_source_projection_gate() {
  if [ "${HOST_SECRET_PROVIDER:-}" != bws ] || [ "${action}" != deploy ]; then
    return 0
  fi
  if [ "${activation_scope}" != text-capture ]; then
    [ "${NATIVE_SOURCE_EMBEDDING_PREFLIGHT_READY:-0}" = "1" ] || { native_source_failure embedding_context_invalid; return 78; }
  fi
  local operation="${BWS_DEPLOY_OPERATION_ID:-}" name="" rc=0 selector="${channel}:${target_sha}"
  if [ "${activation_scope}" = text-capture ]; then
    selector="${selector}:text-capture"
  fi
  [[ "${operation}" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || { native_source_failure source_preflight_failed; return 78; }
  [ "${BWS_DEPLOY_TARGET_REVISION:-}" = "${target_sha}" ] || { native_source_failure source_preflight_failed; return 78; }
  [ -n "${HOST_SECRET_RUNTIME_ENV_FILE_API:-}" ] && \
    [ -f "${HOST_SECRET_RUNTIME_ENV_FILE_API}" ] && \
    [ -r "${HOST_SECRET_RUNTIME_ENV_FILE_API}" ] || { native_source_failure source_preflight_failed; return 78; }
  name="pkm-${channel}-source-bootstrap-${operation}"
  retire_remote_mcp_services || {
    rc=$?
    native_source_failure source_writer_stop_failed
    return "${rc}"
  }
  compose stop api worker watcher heimdal-capture-watch companion-ui || {
    rc=$?
    native_source_failure source_writer_stop_failed
    return "${rc}"
  }
  NATIVE_SOURCE_QUIESCENT=0
  compose run --no-deps -T --name "${name}" \
    --label "yggdrasil.native.operation=${operation}" \
    --label "yggdrasil.native.revision=${target_sha}" \
    -e "NATIVE_SOURCE_BOOTSTRAP=${selector}" api || rc=$?
  local terminal_rc=0
  native_source_terminal_cleanup "${name}" "${rc}" || terminal_rc=$?
  # Only the observer's documented result namespace proves cleanup. A Python
  # import/crash or signal must never admit compensation/runtime writers.
  case "${terminal_rc}" in
    0|79|8[0-9]|9[0-9]|10[0-9]|11[0-3])
      NATIVE_SOURCE_QUIESCENT=1
      rc="${terminal_rc}"
      ;;
    *)
      native_source_failure source_quiescence_failed
      return 78
      ;;
  esac
  case "${rc}" in
    79) printf 'YGGDRASIL_DEPLOY_FAILURE_REASON=vector_projection_failed\n' >&2 ;;
    80) printf 'YGGDRASIL_DEPLOY_FAILURE_REASON=embedding_generation_failed\n' >&2 ;;
    81) printf 'YGGDRASIL_DEPLOY_FAILURE_REASON=vector_index_write_failed\n' >&2 ;;
    82) native_source_failure source_preflight_failed ;;
    83) native_source_failure source_readiness_failed ;;
    84) native_source_failure source_command_failed ;;
    85) native_source_failure source_summary_invalid ;;
    86) native_source_failure source_post_rebuild_failed ;;
    87) native_source_failure source_doctor_failed ;;
    88) native_source_failure source_settings_failed ;;
    89) native_source_failure source_worker_failed ;;
    90) native_source_failure legacy_producer_policy_refused ;;
    91) native_source_failure legacy_source_refused ;;
    92) native_source_failure legacy_admission_refused ;;
    93) native_source_failure legacy_identity_refused ;;
    94) native_source_failure legacy_race_refused ;;
    95) native_source_failure legacy_write_failed ;;
    96) native_source_failure source_worker_timeout ;;
    97) native_source_failure source_worker_terminated ;;
    98) native_source_failure source_worker_oom ;;
    99) native_source_failure legacy_candidate_refused ;;
    100) native_source_failure legacy_authority_refused ;;
    101) native_source_failure legacy_trust_refused ;;
    102) native_source_failure legacy_origin_refused ;;
    103) native_source_failure legacy_payload_shape_refused ;;
    104) native_source_failure legacy_system_path_refused ;;
    105) native_source_failure legacy_profile_refused ;;
    106) native_source_failure legacy_dependency_shape_refused ;;
    107) native_source_failure legacy_retained_history_refused ;;
    108) native_source_failure legacy_relation_retention_refused ;;
    109) native_source_failure legacy_identity_persistence_refused ;;
    110) native_source_failure legacy_identity_mismatch_refused ;;
    111) native_source_failure legacy_identity_ambiguous_refused ;;
    112) native_source_failure legacy_identity_producer_refused ;;
    113) native_source_failure legacy_identity_canonical_refused ;;
    0) ;;
    *) native_source_failure source_worker_failed ;;
  esac
  return "${rc}"
}

run_postmutation_gate() {
  local reason="$1" rc=0
  shift
  "$@" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    if [ "${action}" = "deploy" ]; then
      rollback_failed_startup "${reason}" "${rc}"
    elif [ "${rollback_target_recreated:-0}" != "1" ]; then
      echo "manual rollback failed before target services were established; restoring pre-rollback pin and services" >&2
      rollback_failed_startup "${reason}" "${rc}"
    else
      echo "manual rollback gate failed: ${reason} (status ${rc}); retaining rollback target ${target_sha} instead of restoring pre-rollback pin ${current_sha:-unset}" >&2
    fi
    return "${rc}"
  fi
}

capture_watch_gate() {
  if [ "${CAPTURE_WATCH_CONFIGURED}" != "1" ]; then
    echo "capture-watch gate: skipped (HEIMDAL_CAPTURE_WATCH_DIR not configured)"
    return 0
  fi
  # Surface a broken heimdal-capture-watch (e.g. missing/invalid HEIMDAL_RAW_STORE_KEY, which
  # its own healthcheck fails loud on) at deploy time instead of letting it sit unhealthy and
  # silent. This is a required post-mutation gate: a failure routes through the shared rollback
  # path before a successful deploy receipt is recorded.
  local cid deadline status ps_output rc=0
  ps_output="$(compose ps -q heimdal-capture-watch)" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "capture-watch gate: service lookup failed (status ${rc})" >&2
    return "${rc}"
  fi
  cid="$(head -1 <<<"${ps_output}")"
  if [ -z "${cid}" ]; then
    echo "capture-watch gate: heimdal-capture-watch container not found after deploy" >&2
    return 1
  fi
  deadline=$(( $(date +%s) + 120 ))
  while [ "$(date +%s)" -lt "${deadline}" ]; do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${cid}" 2>/dev/null || echo missing)"
    case "${status}" in
      healthy) return 0 ;;
      unhealthy) echo "capture-watch gate: container unhealthy — check HEIMDAL_RAW_STORE_KEY / HEIMDAL_CAPTURE_WATCH_DIR for channel ${channel}" >&2; return 1 ;;
    esac
    sleep 3
  done
  echo "capture-watch gate: heimdal-capture-watch did not become healthy within 120s (last status: ${status})" >&2
  return 1
}

prod_pending_retry_preflight() {
  # Read-only PROD deploy-only preflight (#3903): detect pending DB-outbox
  # rows already at a terminal retry boundary -- one more failure and the
  # worker dead-letters them on its own, no code change involved. Runs before
  # pin write or Compose mutation so a restart never silently consumes rows
  # that are already deterministically doomed (the #3124 postmortem: eight
  # panel.scan.requested rows already at retry-3 dead-lettered the moment
  # the worker restarted, undetected by every other gate). Never mutates the
  # outbox; deliberately NOT applied to rollback (the prior stable ref must
  # always be recoverable -- docs/RELEASE_CHANNELS/DEFINE_ROLLBACK_CONTRACT.md).
  # DSN sourcing (#3903 rounds 4 and 6): the effective DATABASE_URL/DB_DSN a
  # running prod service binds to is resolved ENTIRELY inside
  # scripts/prod_deploy_retry_preflight.py, by asking
  # app.release_channels.channel_isolation_preflight (the one purpose-built,
  # tested Compose environment:-vs-env_file: resolver) what docker-compose.prod.yml
  # actually binds -- not by this wrapper reading pin/runtime-env files and
  # guessing precedence by hand (rounds 2 and 3 both tried that and were both
  # wrong: Compose's own `environment:` block always wins over `env_file:` for
  # the same key, and the prod overlay sets DATABASE_URL/DB_DSN directly in
  # `environment:`). This wrapper therefore has no DSN of its own to inject;
  # the preflight subprocess inherits this shell's environment exactly as the
  # real `docker compose` invocation below does, AND resolves the same
  # `--env-file "${pin_file}"` interpolation contribution that invocation
  # passes to Compose (round 6: an ambient DATABASE_URL/DB_DSN override still
  # wins over both, matching Compose's real precedence). Nothing is printed
  # either way (#3875 redaction posture). See
  # scripts/prod_deploy_retry_preflight.py and
  # docs/HEALTH.md :: Outbox and dead-letter signals.
  local receipt_json rc=0
  receipt_json="$("${PYTHON}" "${ROOT}/scripts/prod_deploy_retry_preflight.py")" || rc=$?

  # Always emit exactly one status line -- ok / skipped:<reason> / blocked --
  # derived from the receipt's status+reason fields (counts and reason codes
  # only). A silent skip of a prod safety gate is indistinguishable from a
  # pass: the false-green pattern this repo has been burned by.
  printf '%s' "${receipt_json}" | "${PYTHON}" -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
status = data.get("status") or "error"
if status == "skipped":
    line = "prod pending-retry preflight: skipped:" + str(data.get("reason") or "unknown")
elif status == "blocked":
    line = (
        "prod pending-retry preflight: blocked terminal_pending_count="
        + str(data.get("terminal_pending_count"))
    )
elif status == "ok":
    line = "prod pending-retry preflight: ok"
else:
    line = "prod pending-retry preflight: " + str(status)
print(line)
'

  if [ "${rc}" -ne 0 ]; then
    echo "prod deploy blocked before pin or Compose mutation: pending outbox work is already at the terminal retry boundary and would dead-letter on worker startup" >&2
    printf '%s\n' "${receipt_json}" >&2
    echo "guidance: inspect the reported topic(s) (e.g. python -m app.cli events-doctor --path \"\$INDEX_OUTBOX_PATH\") to find why processing keeps failing, resolve the underlying cause, then redeploy; this preflight is read-only and never mutates the outbox" >&2
    return 1
  fi
  return 0
}

dev_test_environment_env_file_clobber_preflight() {
  # Read-only dev/test deploy-only preflight (#4230): detect a CHANNEL_SERVICES
  # service whose explicit `environment:` block resolves a key to an empty
  # string while that service's env_file chain would otherwise supply a
  # non-empty value for the same key -- the exact shape that crash-looped
  # heimdal-capture-watch on every dev-channel deploy until commit f95a6811
  # deleted the offending `environment:` entries (that instance is already
  # fixed; this preflight guards the still-open general class). Runs before
  # write_pin / migration execution, mirroring prod_pending_retry_preflight's
  # placement and rationale: read-only, no Docker, no network, resolved
  # entirely by app.release_channels.channel_isolation_preflight (the one
  # purpose-built, tested Compose environment:-vs-env_file: resolver), never
  # re-derived from pin/runtime-env files by hand. Deliberately NOT applied to
  # rollback or the prod channel (prod's own DSN-scoped gate above is
  # unaffected -- docs/RELEASE_CHANNELS/DEFINE_ROLLBACK_CONTRACT.md).
  local receipt_json rc=0
  receipt_json="$(
    "${PYTHON}" "${ROOT}/scripts/dev_test_environment_clobber_preflight.py" "${channel}"
  )" || rc=$?

  printf '%s' "${receipt_json}" | "${PYTHON}" -c '
import json, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
status = data.get("status") or "error"
if status == "blocked":
    line = (
        "dev/test environment clobber preflight: blocked violation_count="
        + str(data.get("violation_count"))
    )
elif status == "skipped":
    line = "dev/test environment clobber preflight: skipped:" + str(data.get("reason") or "unknown")
elif status == "ok":
    line = "dev/test environment clobber preflight: ok"
else:
    line = "dev/test environment clobber preflight: " + str(status)
print(line)
'

  if [ "${rc}" -ne 0 ]; then
    echo "dev/test deploy blocked before pin or Compose mutation: a service environment: override would clobber a non-empty env_file value (heimdal-capture-watch clobber class, #4230)" >&2
    printf '%s\n' "${receipt_json}" >&2
    echo "guidance: remove the blank environment: override for the reported key(s) so the value rides the env_file chain instead (see docker-compose.yaml's heimdal-capture-watch comment for the pattern); this preflight is read-only and never mutates compose, pin, or env_file layers" >&2
    return 1
  fi
  return 0
}

version_gate() {
  local version_json health_json version_sha health_sha rc=0
  version_json="$(curl -fsS --max-time 10 "http://127.0.0.1:${api_port}/version")" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "version gate: /version fetch failed (status ${rc})" >&2
    return "${rc}"
  fi
  rc=0
  health_json="$(curl -fsS --max-time 10 "http://127.0.0.1:${api_port}/api/health")" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "version gate: /api/health fetch failed (status ${rc})" >&2
    return "${rc}"
  fi
  rc=0
  version_sha="$("${PYTHON}" -c 'import json,sys; print(json.load(sys.stdin).get("git_sha", ""))' <<<"${version_json}")" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "version gate: /version response parse failed (status ${rc})" >&2
    return "${rc}"
  fi
  rc=0
  health_sha="$("${PYTHON}" -c 'import json,sys; data=json.load(sys.stdin); value=data.get("version"); print(value.get("git_sha", "") if isinstance(value, dict) else (value if isinstance(value, str) else ""))' <<<"${health_json}")" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "version gate: /api/health response parse failed (status ${rc})" >&2
    return "${rc}"
  fi
  [ "${version_sha}" = "${target_sha}" ] || {
    echo "/version reported ${version_sha}, expected ${target_sha}" >&2
    return 1
  }
  [ "${health_sha}" = "${target_sha}" ] || {
    echo "/api/health version reported ${health_sha}, expected ${target_sha}" >&2
    return 1
  }
}

fleet_model_fitness_gate() {
  local receipt_json rc=0
  local -a fitness_args=("${channel}" --root "${ROOT}" --json --require-pinned)
  if [ "${CAPTURE_WATCH_CONFIGURED}" = "1" ]; then
    fitness_args+=(--capture-watch-configured)
  else
    fitness_args+=(--capture-watch-disabled)
  fi
  receipt_json="$("${PYTHON}" -m app.release_channels.fleet_model_fitness "${fitness_args[@]}")" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    echo "fleet-model fitness gate failed" >&2
    if [ -n "${receipt_json}" ]; then
      echo "${receipt_json}" >&2
    fi
    return "${rc}"
  fi
  FLEET_MODEL_FITNESS_JSON="${receipt_json}"
  export FLEET_MODEL_FITNESS_JSON
}

record_receipt() {
  local receipt_path receipt_tmp promotion_path promotion_tmp promotion_backup timestamp rc
  timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  mkdir -p "${receipt_dir}" || return $?
  receipt_path="${receipt_dir}/${channel}-latest.json"
  receipt_tmp="$(mktemp "${receipt_path}.tmp.XXXXXX")" || return $?
  "${PYTHON}" - "$receipt_tmp" <<PY
import json
import os
import sys
from pathlib import Path

payload = {
    "channel": "${channel}",
    "action": "${action}",
    "sha": "${target_sha}",
    "previous_sha": "${current_sha}",
    "image": "${image_repository}:${target_sha}${image_digest:+@${image_digest}}",
    "image_digest": "${image_digest}",
    "automatic": "${automatic}" == "1",
    "recorded_at": "${timestamp}",
    "migration_receipt": json.loads(os.environ.get("MIGRATION_RECEIPT_JSON", "{}")),
    "fleet_model_fitness": json.loads(os.environ.get("FLEET_MODEL_FITNESS_JSON", "{}")),
    "embedding_rebuild_required_acknowledged": (
        os.environ.get("DEPLOY_EMBEDDING_REBUILD_REQUIRED_ACK", "0") == "1"
    ),
}
# Only where remote MCP was running before the deploy (#6823): restored or failed.
if "${REMOTE_MCP_RESTORE_RESULT}" in ("restored", "failed"):
    payload["remote_mcp_restore"] = "${REMOTE_MCP_RESTORE_RESULT}"
scope = "${activation_scope}"
if scope != "full":
    payload.update(activation_scope=scope, full_channel_qualified=False)
if payload["channel"] == "prod" and payload["action"] == "deploy":
    payload["stable_promotion"] = json.loads(os.environ["DEPLOY_PROMOTION_ADMISSION_JSON"])
Path(sys.argv[1]).write_text(
    json.dumps(payload, indent=2, sort_keys=True) + "\\n",
    encoding="utf-8",
)
PY
  rc=$?
  if [ "${rc}" -ne 0 ]; then
    rm -f "${receipt_tmp}"
    return "${rc}"
  fi
  if [ "${channel}" = "prod" ]; then
    mkdir -p "${promotion_dir}" || {
      rc=$?
      rm -f "${receipt_tmp}"
      return "${rc}"
    }
    promotion_path="${promotion_dir}/prod-deploy-${target_sha}.json"
    promotion_tmp="$(mktemp "${promotion_path}.tmp.XXXXXX")" || {
      rc=$?
      rm -f "${receipt_tmp}"
      return "${rc}"
    }
    promotion_backup=""
    if [ -f "${promotion_path}" ]; then
      promotion_backup="$(mktemp "${promotion_path}.backup.XXXXXX")" || {
        rc=$?
        rm -f "${receipt_tmp}" "${promotion_tmp}"
        return "${rc}"
      }
      rc=0
      cp "${promotion_path}" "${promotion_backup}" || rc=$?
      if [ "${rc}" -ne 0 ]; then
        rm -f "${receipt_tmp}" "${promotion_tmp}" "${promotion_backup}"
        return "${rc}"
      fi
    fi
    rc=0
    cp "${receipt_tmp}" "${promotion_tmp}" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      rm -f "${receipt_tmp}" "${promotion_tmp}"
      if [ -n "${promotion_backup}" ]; then
        rm -f "${promotion_backup}"
      fi
      return "${rc}"
    fi
    rc=0
    mv "${promotion_tmp}" "${promotion_path}" || rc=$?
    if [ "${rc}" -ne 0 ]; then
      rm -f "${receipt_tmp}" "${promotion_tmp}"
      if [ -n "${promotion_backup}" ]; then
        rm -f "${promotion_backup}"
      fi
      return "${rc}"
    fi
  fi
  rc=0
  mv "${receipt_tmp}" "${receipt_path}" || rc=$?
  if [ "${rc}" -ne 0 ]; then
    rm -f "${receipt_tmp}"
    if [ "${channel}" = "prod" ]; then
      if [ -n "${promotion_backup}" ]; then
        if ! mv "${promotion_backup}" "${promotion_path}"; then
          echo "deploy receipt rollback failed to restore existing promotion receipt ${promotion_path}" >&2
        fi
      else
        rm -f "${promotion_path}"
      fi
    fi
    return "${rc}"
  fi
  if [ -n "${promotion_backup:-}" ]; then
    rm -f "${promotion_backup}"
  fi
  echo "recorded deploy receipt: ${receipt_path}"
}

echo "deploy plan: action=${action} channel=${channel} current=${current_sha:-unset} target=${target_sha} image=${image_repository}:${target_sha}"
if [ "${action}" = "rollback" ] && [ "${dry_run}" = "1" ]; then
  echo "dry-run: stopping before pin write, docker recreate, health gate, and receipt write"
  exit 0
fi
if [ "${action}" = "deploy" ]; then
  deploy_channel_tts_config_preflight "${ROOT}" "${channel}" "${pin_file}" || exit $?
else
  # Rollback must remain reachable even when the caller carries a stale TTS
  # selector whose host directory no longer exists. Bypass deploy validation,
  # pin the tracked disabled fallback, and clear the machine-local root before
  # the first Compose parse so fail-closed bind semantics cannot block recovery.
  DEPLOY_TTS_CONFIG_GOVERNED=1
  DEPLOY_TTS_ENABLED=false
  unset DEPLOY_TTS_HOST_ROOT
  export DEPLOY_TTS_CONFIG_GOVERNED DEPLOY_TTS_ENABLED
fi
if [ "${channel}" = "dev" ] || [ "${channel}" = "test" ] || [ "${channel}" = "prod" ]; then
  preflight_capture_watch_config "${DEPLOY_CHANNEL_RUNTIME_ENV_FILE}" || exit $?
fi
migration_from_sha="${current_sha:-}"
if [ "${action}" = "deploy" ] && [ -f "${migration_pending_file}" ]; then
  pending_target="$(read_pending_migration_field TARGET_SHA || true)"
  pending_from="$(read_pending_migration_field FROM_SHA || true)"
  pending_ack="$(read_pending_migration_field ACK_FORWARD_ONLY || true)"
  if [ -z "${pending_target}" ] || [ -z "${pending_from}" ]; then
    echo "migration retry blocked: pending migration marker is incomplete: ${migration_pending_file}" >&2
    exit 88
  fi
  if [ "${pending_target}" != "${target_sha}" ]; then
    echo "migration retry blocked: pending target ${pending_target} must be reconciled before deploying ${target_sha}" >&2
    exit 88
  fi
  if [ "${pending_from}" = "${migration_no_baseline_marker}" ]; then
    # First-ever deploy of this channel: replay the full-tree classification.
    migration_from_sha=""
  else
    migration_from_sha="${pending_from}"
  fi
  if [ "${pending_ack}" = "1" ]; then
    ack_forward_only=1
    MIGRATION_PENDING_ACK=1
  fi
  echo "migration retry: revalidating ${migration_from_sha:-<no-baseline>}..${target_sha} from durable pending marker"
fi
DEPLOY_FAILURE_STAGE=migration_inventory
migration_gate "${migration_from_sha}" "${target_sha}"
if [ "${action}" = "deploy" ] && [ "${channel}" = "prod" ] && \
    [ "${MIGRATION_PENDING_ACK}" = "1" ] && [ "${MIGRATIONS_CHECKED}" -eq 0 ]; then
  # A prior acknowledged empty-delta attempt may have committed its live
  # forward-only migration before losing the client result. The durable
  # same-target marker plus a freshly recomputed empty Git migration delta
  # keeps retry execution explicit even when the new probe says the DB is at
  # the candidate head. FROM_SHA and TARGET_SHA may be different code commits.
  PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING=1
fi

if [ "${dry_run}" = "1" ]; then
  echo "dry-run: stopping before pin write, docker recreate, health gate, and receipt write"
  exit 0
fi

# This gate must stay after dry-run (which performs no mutation) but before
# every pin, marker, volume, Docker, or writer-stop operation. Archive readiness
# must be established before the Keychain-backed migration secret is read.
DEPLOY_FAILURE_STAGE=preflight
heimdal_raw_migration_secret_preflight || exit $?

if ! scripts/companion_ui_postdeploy_smoke.sh preflight; then
  echo "companion UI preflight failed before channel mutation" >&2
  exit 86
fi

if [ "${action}" = "deploy" ] && [ "${channel}" = "prod" ]; then
  "${PYTHON}" "${ROOT}/scripts/prod_devui_gateway_preflight.py" \
    "${ROOT}/docker-compose.prod.yml" || exit $?
fi

# Deploy-only by contract (#3903 Constraints): rollback must stay ungated so
# the prior stable ref is always recoverable (DEFINE_ROLLBACK_CONTRACT.md).
if [ "${channel}" = "prod" ] && [ "${action}" = "deploy" ]; then
  prod_pending_retry_preflight || exit 87
fi

# Same deploy-only-by-contract posture as the prod gate above (#4230): dev and
# test never previously ran any Compose environment:-vs-env_file: precedence
# check before mutation. Where the Compose files follow the version, the same check runs
# on the target's files in admit_version_compose_files (#7153).
if { [ "${channel}" = "dev" ] || [ "${channel}" = "test" ]; } && [ "${action}" = "deploy" ] && \
    ! compose_files_follow_version; then
  dev_test_environment_env_file_clobber_preflight || exit 90
fi

# Prime the same live production gate that the real migration container will
# re-run after writer drain. Run all no-Docker admission preflights first, so a
# blocked host or channel preflight remains Docker-free. This joins the deploy
# acknowledgment to the target-bound token before any host-state, pin, volume,
# runtime, writer-stop, or database mutation.
DEPLOY_FAILURE_STAGE=migration_ack
prepare_prod_forward_only_ack || exit $?

DEPLOY_FAILURE_STAGE=runtime_prepare
prepare_instance_ownership_host_state_dir
classify_rollback_runtime || exit $?

if [ "${scalar_rollback}" = "1" ]; then
  prepare_scalar_rollback_environment || exit $?
fi

if [ "${action}" = "rollback" ]; then
  INSTANCE_STATE_LEGACY_ROLLBACK=1
else
  INSTANCE_STATE_LEGACY_ROLLBACK=0
fi
export INSTANCE_STATE_LEGACY_ROLLBACK

ensure_prod_instance_state_volume

DEPLOY_EMBEDDING_REBUILD_REQUIRED_ACK="${ack_embedding_rebuild_required}"
export DEPLOY_EMBEDDING_REBUILD_REQUIRED_ACK

# Before the first mutation: which remote MCP services run now (#6823).
capture_remote_mcp_services || exit $?

DEPLOY_FAILURE_STAGE=pin_write
if [ "${action}" = "deploy" ] && [ "${HOST_SECRET_PROVIDER:-}" = bws ]; then
  snapshot_previous_pin_before_deploy || exit $?
fi
if [ "${action}" = "deploy" ] && compose_files_follow_version; then
  admit_version_compose_files || exit $?
fi
if [ "${action}" = "deploy" ] && \
    { [ "${MIGRATIONS_CHECKED}" -gt 0 ] || \
      [ "${PROD_EMPTY_DELTA_FORWARD_ONLY_PENDING}" = "1" ]; } && \
    [ ! -f "${migration_pending_file}" ]; then
  write_pending_migration "${migration_from_sha}" "${target_sha}"
  MIGRATION_PENDING_MARKER_CREATED=1
fi
if [ "${scalar_rollback}" = "1" ]; then
  # Scalar compatibility mode is not a channel downgrade. Keep the capable
  # current image pinned as the durable trusted guard and record the old target
  # in the ordinary rollback anchor, so the same command can resume without an
  # explicit SHA after a crash or partial container establishment.
  write_pin "${previous_pin_file}" "${target_sha}"
elif [ -n "${current_sha}" ] && { [ "${current_sha}" != "${target_sha}" ] || [ "${current_digest}" != "${image_digest}" ] || [ "${current_activation_scope}" != "${activation_scope}" ]; }; then
  # A same-target retry (or same-SHA redeploy) reads current_sha == target_sha
  # because a prior failed attempt already advanced the pin; overwriting the
  # rollback anchor with the failed target would make the true last-known-good
  # SHA unrecoverable through the rollback contract.
  write_pin "${previous_pin_file}" "${current_sha}" "${current_digest}" "${current_activation_scope}"
fi
if [ "${scalar_rollback}" != "1" ]; then
  write_pin "${pin_file}" "${target_sha}" "${image_digest}" "${activation_scope}"
  COMPOSE_FILES_AWAIT_PIN=0
fi
rollback_target_recreated=0

postdeploy_smoke_gate() {
  COMPANION_UI_ALLOW_EMBEDDING_REBUILD_REQUIRED="${ack_embedding_rebuild_required}" \
    COMPANION_UI_EXPECTED_SHA="${target_sha}" \
    scripts/companion_ui_postdeploy_smoke.sh "${channel}"
}

DEPLOY_FAILURE_STAGE=image_pull
if [ "${scalar_rollback}" = "1" ]; then
  run_postmutation_gate "image pull failed" \
    compose pull scalar-rollback-guard api scalar-rollback-gateway || exit $?
else
  run_postmutation_gate "image pull failed" \
    pull_channel_images || exit $?
fi
if [ "${action}" = "deploy" ]; then
  DEPLOY_FAILURE_STAGE=source_projection
  native_source_embedding_preflight_gate || {
    source_preflight_rc=$?
    if [ "${MIGRATION_EXECUTION_STARTED}" != "1" ] && restore_pre_migration_deploy_pin; then
      echo "native source embedding preflight failed before writer drain; pre-migration pin state restored and app services were not stopped" >&2
    else
      if [ -n "${PREVIOUS_PIN_SNAPSHOT_FILE}" ]; then
        PREVIOUS_PIN_SNAPSHOT_PRESERVE=1
      fi
      if [ -n "${CURRENT_PIN_SNAPSHOT_FILE}" ]; then
        CURRENT_PIN_SNAPSHOT_PRESERVE=1
      fi
      echo "native source embedding preflight failed before writer drain; app services were not stopped but pre-migration pin/marker restoration failed" >&2
      exit 78
    fi
    exit "${source_preflight_rc}"
  }
fi
if [ "${scalar_rollback}" != "1" ] && [ "${action}" = "deploy" ]; then
  DEPLOY_FAILURE_STAGE=scalar_retirement
  run_postmutation_gate "scalar rollback service retirement failed" \
    retire_scalar_rollback_services || exit $?
fi
if [ "${action}" = "deploy" ]; then
  DEPLOY_FAILURE_STAGE=instance_prepare
  # The writer census below counts every host app process, so the remote services stop
  # with the other writers before the fence (#6823).
  run_postmutation_gate "remote MCP retirement failed" retire_remote_mcp_services || exit $?
  instance_prepare_rc=0
  run_postmutation_gate "instance-state deployment preparation failed" \
    prepare_instance_state_deployment compose "${channel}" "${pin_file}" ordinary logical || instance_prepare_rc=$?
  if [ "${instance_prepare_rc}" -ne 0 ]; then
    deploy_failure_reason "${INSTANCE_STATE_DEPLOYMENT_STEP:-}"
    exit "${instance_prepare_rc}"
  fi
fi
DEPLOY_FAILURE_STAGE=migration_apply
run_postmutation_gate "migration execution failed" apply_changed_migrations || exit $?
DEPLOY_FAILURE_STAGE=source_projection
run_postmutation_gate "native source projection gate failed" \
  native_source_projection_gate || exit $?
DEPLOY_FAILURE_STAGE=service_recreate
run_postmutation_gate "service recreate/liveness gate failed" \
  recreate_channel_services || exit $?
rollback_target_recreated=1
if [ "${scalar_rollback}" = "1" ]; then
  DEPLOY_FAILURE_STAGE=scalar_runtime
  run_postmutation_gate "scalar rollback runtime gate failed" \
    scalar_rollback_runtime_gate || exit $?
elif [ "${activation_scope}" = text-capture ]; then
  # Foundational admission/migrations and the no-replay source preflight above
  # remain mandatory. These observations qualify only this bounded surface.
  DEPLOY_FAILURE_STAGE=health
  run_postmutation_gate "text activation observation failed" text_activation_gate || exit $?
  DEPLOY_FAILURE_STAGE=version
  run_postmutation_gate "version gate failed" version_gate || exit $?
else
  DEPLOY_FAILURE_STAGE=embedding_configuration
  run_postmutation_gate "embedding provider configuration preflight failed" \
    embedding_provider_preflight_gate || exit $?
  DEPLOY_FAILURE_STAGE=health
  run_postmutation_gate "health gate failed" health_gate || exit $?
  DEPLOY_FAILURE_STAGE=version
  run_postmutation_gate "version gate failed" version_gate || exit $?
  DEPLOY_FAILURE_STAGE=fleet_fitness
  run_postmutation_gate "fleet-model fitness gate failed" \
    fleet_model_fitness_gate || exit $?
  DEPLOY_FAILURE_STAGE=ui_smoke
  run_postmutation_gate "companion UI post-deploy smoke failed" \
    postdeploy_smoke_gate || exit $?
  DEPLOY_FAILURE_STAGE=capture_watch
  run_postmutation_gate "required capture-watch gate failed" \
    capture_watch_gate || exit $?
fi
DEPLOY_FAILURE_STAGE=remote_mcp_restore
restore_remote_mcp_services_after_deploy
DEPLOY_FAILURE_STAGE=receipt
run_postmutation_gate "deploy receipt creation failed" record_receipt || exit $?
