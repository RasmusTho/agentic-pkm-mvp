#!/usr/bin/env bash

_instance_state_deployment_lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${_instance_state_deployment_lib_dir}/instance_ownership_host_state.sh"
unset _instance_state_deployment_lib_dir

# Best-effort self-release of the host-global deployment lease this producer
# claimed when it began. Called only on a failure path after that successful
# claim and before a successful finalization, so an abandoned deployment does
# not strand the lease, the public lease copy, and the channel restart fence
# that block every later runtime consumer and deploy attempt. The release is
# self-scoped: it only ever clears a lease whose recorded channel and
# controller identity match the ones passed here, so it can never disturb a
# lease still owned by another deployment. Its own failure is logged and
# swallowed; the caller's original failure is always the reported outcome.
_release_abandoned_instance_state_deployment_lease() {
  local compose_function="$1"
  local channel="$2"
  local runtime_user="$3"
  local controller_pid="$4"
  local controller_start_token="$5"
  if [ -z "${controller_start_token}" ]; then
    return 0
  fi
  if ! "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime deployment-release \
      --channel "${channel}" \
      --host-global-root /app/instance-ownership \
      --controller-pid "${controller_pid}" \
      --controller-start-token "${controller_start_token}"; then
    echo "warning: failed to release the abandoned host-global deployment lease" >&2
  fi
}

# Deliver a privately-owned copy of a locally-produced JSON inventory directly
# onto the host-global directory that is bind-mounted at /app/instance-ownership
# inside every instance-ownership consumer, instead of round-tripping the
# content through a `docker compose run ... < file` pipe (#4536). That pipe's
# stdin is the same command-invocation stdin `deploy_channel_compose` used for
# its own SIGNBOARD_ROOT override document, so both a caller-supplied pipe and
# the wrapper's own override document needed sole ownership of it at once and
# the pipe always lost. Writing straight to the bind-mounted host path removes
# that shared dependency for these two producer deliveries entirely.
_instance_state_deployment_deliver_private_inventory() {
  local source_path="${1:?source path required}"
  local host_target_path="${2:?host target path required}"
  local uid="${3:?uid required}"
  local gid="${4:?gid required}"
  local target_dir target_name temporary_path
  if [ ! -s "${source_path}" ]; then
    echo "instance state deployment: refusing to deliver an empty or missing inventory (${source_path})" >&2
    return 1
  fi
  target_dir="$(dirname "${host_target_path}")"
  target_name="$(basename "${host_target_path}")"
  temporary_path="$(mktemp "${target_dir}/.${target_name}.tmp.XXXXXX")" || return $?
  if ! ( umask 077 && cat -- "${source_path}" > "${temporary_path}" ); then
    rm -f -- "${temporary_path}"
    return 1
  fi
  if ! chmod 0600 "${temporary_path}" || ! chown "${uid}:${gid}" "${temporary_path}"; then
    rm -f -- "${temporary_path}"
    return 1
  fi
  if [ ! -s "${temporary_path}" ]; then
    rm -f -- "${temporary_path}"
    echo "instance state deployment: delivered inventory is empty (${host_target_path})" >&2
    return 1
  fi
  if ! mv -f -- "${temporary_path}" "${host_target_path}"; then
    rm -f -- "${temporary_path}"
    return 1
  fi
}

# Map a /app/instance-ownership/... container path to its host-side bind-mount
# equivalent under INSTANCE_OWNERSHIP_HOST_STATE_DIR. Only container paths
# under that mount can be delivered directly; anything else is a
# misconfiguration this producer does not support.
_instance_state_deployment_host_ownership_path() {
  local container_path="${1:?container path required}"
  case "${container_path}" in
    /app/instance-ownership/*)
      printf '%s/%s\n' "${INSTANCE_OWNERSHIP_HOST_STATE_DIR}" "${container_path#/app/instance-ownership/}"
      ;;
    *)
      return 1
      ;;
  esac
}

_write_settings_rebind_floor_receipt() {
  local channel="${1:?channel required}"
  local phase="${2:?phase required}"
  local receipt_path
  case "${phase}" in
    pending|installed) ;;
    *)
      echo "instance state deployment: invalid settings rebind floor phase" >&2
      return 78
      ;;
  esac
  receipt_path="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/settings-rebind-runtime-floor-${channel}.json"
  python3 - "${receipt_path}" "${channel}" "${phase}" <<'PY'
import json
import os
import stat
import sys
import tempfile

path, channel, phase = sys.argv[1:]
directory = os.path.dirname(path)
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
    raise SystemExit("settings rebind receipt runtime identity is invalid")
else:
    uid_text = raw_uid.lstrip("0") or "0"
    gid_text = raw_gid.lstrip("0") or "0"
    if (
        len(uid_text) > 10
        or len(gid_text) > 10
    ):
        raise SystemExit("settings rebind receipt runtime identity is out of range")
    runtime_uid, runtime_gid = int(uid_text), int(gid_text)
    if runtime_uid > 4_294_967_294 or runtime_gid > 4_294_967_294:
        raise SystemExit("settings rebind receipt runtime identity is out of range")
if os.geteuid() != 0 and (runtime_uid != os.geteuid() or runtime_gid != os.getegid()):
    raise SystemExit("settings rebind receipt runtime identity differs from the caller")
metadata = os.lstat(directory)
if (
    not stat.S_ISDIR(metadata.st_mode)
    or metadata.st_uid != runtime_uid
    or metadata.st_gid != runtime_gid
    or stat.S_IMODE(metadata.st_mode) != 0o700
):
    raise SystemExit("settings rebind receipt directory is not private")
payload = {
    "schema": "agentic-pkm.settings-rebind-runtime-floor.v1",
    "channel": channel,
    "phase": phase,
    "minimum_settings_rebind_runtime": "1",
}
descriptor, temporary = tempfile.mkstemp(
    prefix=os.path.basename(path) + ".tmp.", dir=directory
)
try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        if os.geteuid() == 0:
            os.fchown(handle.fileno(), runtime_uid, runtime_gid)
        json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
}

# Explicit operator recovery for exactly one missing active ownership lease.
# This is deliberately not called by deploy/start: the failed deployment must
# already have left its host-global restart fence and proved quiescence in
# place, and the operator must name the existing binding. No JSON file is
# edited by this path and it never starts a writer.
recover_lost_instance_state_lease() {
  local compose_function="$1"
  local channel="$2"
  local binding_id="${INSTANCE_LOST_LEASE_BINDING_ID:-}"
  local backup_root="${INSTANCE_STATE_RECOVERY_BACKUP_PATH:-/app/instance-ownership/backups/${channel}/lost-lease-recovery}"
  if [ -z "${binding_id}" ]; then
    echo "instance state recovery: INSTANCE_LOST_LEASE_BINDING_ID is required" >&2
    return 78
  fi
  "${compose_function}" run --rm --no-deps -T instance-state-init \
    python -m app.instance.runtime deployment-recover-lost-lease \
      --channel "${channel}" \
      --instance-state-root /app/instance-state \
      --host-global-root /app/instance-ownership \
      --backup-root "${backup_root}" \
      --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
      --owner-receipt-path /app/instance-ownership/legacy-owner-inventory.json \
      --vault-binding-id "${binding_id}"
}

# Read one non-secret setting from a channel env file without sourcing it into
# the deployer's shell. Compose treats a non-empty shell value as the winner
# over --env-file, so the caller must resolve that same precedence before any
# deployment mutation. This parser intentionally accepts only the simple
# dotenv assignment form used by config/deploy/*.env and applies the same
# bounded inline-comment/quote handling as load_env_defaults_file.
_instance_state_deployment_env_value() {
  local env_file="${1:?env file required}"
  local key="${2:?env key required}"
  local record_mode="${3:-legacy}"
  [ -f "${env_file}" ] || return 0
  awk -v key="${key}" -v logical="${record_mode}" '
    # A quoted dotenv record may span physical lines. Never interpret a
    # continuation as a second assignment to the requested channel key.
    function quote_closed(value, q, start,    pos, char, escaped, suffix) {
      for (pos = start; pos <= length(value); pos++) {
        char = substr(value, pos, 1)
        if (escaped) { escaped = 0; continue }
        if (char == "\\") { escaped = 1; continue }
        if (char == q) {
          suffix = substr(value, pos + 1)
          sub(/^[[:space:]]+/, "", suffix)
          return suffix == "" || substr(suffix, 1, 1) == "#"
        }
      }
      return 0
    }
    {
      line = $0
      if (logical == "logical" && record_quote != "") {
        if (quote_closed(line, record_quote, 1)) record_quote = ""
        next
      }
      sub(/^[[:space:]]+/, "", line)
      sub(/^export[[:space:]]+/, "", line)
      if (logical == "logical" && match(line, /^[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=/)) {
        record_value = substr(line, RLENGTH + 1)
        sub(/^[[:space:]]+/, "", record_value)
        record_start = substr(record_value, 1, 1)
        if ((record_start == "\"" || record_start == "\047") && !quote_closed(record_value, record_start, 2)) {
          record_quote = record_start
        }
      }
    }
    match(line, "^" key "[[:space:]]*=") == 1 {
      matches += 1
      value = substr(line, RSTART + RLENGTH)
      sub(/^[[:space:]]+/, "", value)
      sub(/[[:space:]]+$/, "", value)
      first = substr(value, 1, 1)
      if (first == "\"" || first == "\047") {
        quote = first
        closing = 0
        for (pos = 2; pos <= length(value); pos++) {
          if (substr(value, pos, 1) == quote) {
            closing = pos
            break
          }
        }
        if (closing > 0) {
          suffix = substr(value, closing + 1)
          sub(/^[[:space:]]+/, "", suffix)
          if (suffix == "" || substr(suffix, 1, 1) == "#") {
            value = substr(value, 2, closing - 2)
          }
        }
      } else {
        # Compose treats # as an inline comment in an unquoted value only
        # when it follows whitespace; a # inside a value remains data.
        sub(/[[:space:]]+#.*/, "", value)
        sub(/[[:space:]]+$/, "", value)
      }
    }
    END {
      if (logical == "logical" && record_quote != "") exit 3
      if (matches > 1) exit 2
      if (matches == 1) print value
    }
  ' "${env_file}"
}

_instance_state_deployment_default_legacy_path() {
  local channel="${1:?channel required}"
  case "${channel}" in
    test) printf '%s\n' /app/tmp-test/agentic-pkm/app-local.md ;;
    dev|prod) printf '%s\n' /app/tmp/agentic-pkm/app-local.md ;;
    *)
      echo "instance state deployment: unsupported channel for legacy settings preflight" >&2
      return 78
      ;;
  esac
}

# Resolve the path exactly as Compose's ${VAR:-default} expression does for
# the instance-state-init environment. The config/deploy file is passed by
# deploy_channel.sh; start_full_system.sh has already loaded its channel file
# into the environment and therefore passes no second file here.
_instance_state_deployment_effective_legacy_path() {
  local channel="${1:?channel required}"
  local channel_env_file="${2:-}"
  local record_mode="${3:-legacy}"
  local configured_path=""
  local parser_rc=0

  # Compose's ${VAR:-default} distinguishes an explicitly empty environment
  # value from an unset value when resolving the service's environment block:
  # an empty override selects the canonical default rather than env_file data.
  if [ "${DESIGN_HANDOFF_APP_LOCAL_SETTINGS+x}" = x ]; then
    if [ -n "${DESIGN_HANDOFF_APP_LOCAL_SETTINGS}" ]; then
      printf '%s\n' "${DESIGN_HANDOFF_APP_LOCAL_SETTINGS}"
    else
      _instance_state_deployment_default_legacy_path "${channel}"
    fi
    return 0
  fi
  if [ -n "${channel_env_file}" ] && [ -f "${channel_env_file}" ]; then
    if configured_path="$(_instance_state_deployment_env_value \
      "${channel_env_file}" DESIGN_HANDOFF_APP_LOCAL_SETTINGS "${record_mode}")"; then
      :
    else
      parser_rc=$?
      if [ "${parser_rc}" -eq 2 ]; then
        echo "instance state deployment: duplicate DESIGN_HANDOFF_APP_LOCAL_SETTINGS declarations; refusing before initialization" >&2
      else
        echo "instance state deployment: channel legacy settings configuration could not be read; refusing before initialization" >&2
      fi
      return 78
    fi
    if [ -n "${configured_path}" ]; then
      printf '%s\n' "${configured_path}"
      return 0
    fi
  fi
  _instance_state_deployment_default_legacy_path "${channel}"
}

# The ordinary one-shot has only its channel runtime-tmp mount. There is no
# safe host-side resolution or receipt handoff for this legacy input here, so
# admit only the exact canonical container path for the selected channel.
# Rejecting every alias also rejects traversal, repeated/relative components,
# unsupported /app locations, and symlink-like namespace escapes without
# attempting to resolve a path the host cannot see inside the container.
_instance_state_deployment_validate_legacy_path() {
  local channel="${1:?channel required}"
  local legacy_path="${2:?legacy path required}"
  case "${channel}:${legacy_path}" in
    dev:/app/tmp/agentic-pkm/app-local.md|prod:/app/tmp/agentic-pkm/app-local.md|test:/app/tmp-test/agentic-pkm/app-local.md)
      return 0
      ;;
  esac

  local path_class="unsupported_container_location"
  case "${legacy_path}" in
    *"/../"*|*/..|../*|..|*"/./"*|*/.|*"//"*)
      path_class="noncanonical_or_traversal" ;;
    /Users/*|/Volumes/*)
      path_class="absolute_host_path" ;;
    /*)
      path_class="unsupported_absolute_path" ;;
    *)
      path_class="relative_or_unresolved_path" ;;
  esac
  echo "instance state deployment: configured DESIGN_HANDOFF_APP_LOCAL_SETTINGS rejected path_class=${path_class}; refusing before initialization" >&2
  return 78
}

preflight_instance_state_deployment_legacy_settings() {
  local channel="${1:?channel required}"
  local channel_env_file="${2:-}"
  local record_mode="${3:-legacy}"
  local legacy_path=""
  local parser_rc=0
  # Startup checks the pin itself even when an environment override wins.
  # The deployment path retains its existing precedence and reader behavior.
  if [ "${record_mode}" = logical ] && [ -f "${channel_env_file}" ]; then
    if _instance_state_deployment_env_value \
      "${channel_env_file}" DESIGN_HANDOFF_APP_LOCAL_SETTINGS logical >/dev/null; then
      :
    else
      parser_rc=$?
      if [ "${parser_rc}" -eq 2 ]; then
        echo "instance state deployment: duplicate DESIGN_HANDOFF_APP_LOCAL_SETTINGS declarations; refusing before initialization" >&2
      else
        echo "instance state deployment: channel legacy settings configuration could not be read; refusing before initialization" >&2
      fi
      return 78
    fi
  fi
  if ! legacy_path="$(_instance_state_deployment_effective_legacy_path \
    "${channel}" "${channel_env_file}" "${record_mode}")"; then
    return 78
  fi
  _instance_state_deployment_validate_legacy_path "${channel}" "${legacy_path}"
}

# MVR-01B deploy/start producer. The caller supplies its channel-aware compose
# function so the same fenced sequence is used by pinned deploys and local
# full-system starts.
# Explicit future operator seam. No ordinary deploy/start caller selects this
# mode. All authority commands run natively from this reviewed tree; this
# function neither grants namespaces nor installs an interpreter/dependency.
prepare_test_dormant_ownership_window() {
  local test_real_compose_function="${1:?TEST compose function required}"
  local channel_env_file="${2:?TEST environment file required}"
  local test_native_python="${3:?existing native interpreter required}"
  local test_source_revision="${4:?reviewed exact revision required}"
  local test_native_state="${5:?existing native instance-state root required}"
  local test_native_legacy="${6:?native legacy source path required}"
  local test_native_context_sha256=""
  [ -x "${test_native_python}" ] || return 78
  prepare_instance_state_deployment _test_dormant_native_compose test "${channel_env_file}" test-dormant-ownership
}

_test_dormant_native_python() {
  local current
  current="$(cd "${repo_root}" && "${test_native_python}" -m app.instance.runtime deployment-qualify-native \
    --channel test --source-root "${repo_root}" --expected-revision "${test_source_revision}" \
    --instance-state-root "${test_native_state}" --host-global-root "${INSTANCE_OWNERSHIP_HOST_STATE_DIR}" \
    --controller-pid "${controller_pid}" --controller-start-token "${controller_start_token}" \
    --runtime-uid "${runtime_uid}" --runtime-gid "${runtime_gid}" --native-launcher "${test_native_python}")" || return 78
  [[ "${current}" = *"\"native_context_sha256\": \"${test_native_context_sha256}\""* ]] || return 78
  ( cd "${repo_root}" && "${test_native_python}" "$@" )
}

_test_dormant_native_compose() {
  local -a native_args=()
  local -a begin_context_args=()
  local found=0 token
  if [ "$1" != run ]; then
    "${test_real_compose_function}" "$@"
    return $?
  fi
  # Only this producer's native authority commands are eligible. The ordinary
  # init one-shot is unnecessary: qualification required existing private roots.
  while [ "$#" -gt 0 ]; do
    if [ "$1" = python ] && [ "${2:-}" = -m ] && [ "${3:-}" = app.instance.runtime ]; then
      shift 3
      found=1
      break
    fi
    shift
  done
  [ "${found}" -eq 1 ] || return 0
  case "$1" in deployment-begin|deployment-prove|deployment-release|deployment-bind-owner-proof) ;;
    *) return 78 ;;
  esac
  if [ "$1" = deployment-begin ]; then
    begin_context_args=(--native-source-root "${repo_root}" --native-source-revision "${test_source_revision}"
      --native-launcher "${test_native_python}" --expected-native-context-sha256 "${test_native_context_sha256}")
  fi
  for token in "$@"; do
    case "${token}" in
      /app/instance-state) token="${test_native_state}" ;;
      /app/instance-ownership) token="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}" ;;
      /app/instance-ownership/*) token="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/${token#/app/instance-ownership/}" ;;
    esac
    native_args+=("${token}")
  done
  _test_dormant_native_python -m app.instance.runtime "${native_args[@]}" ${begin_context_args[@]+"${begin_context_args[@]}"} >/dev/null
}

# Bounded failure reasons (#6823): the supervised deploy keeps no raw stderr, so the
# producer names the step it is in. When it returns non-zero,
# INSTANCE_STATE_DEPLOYMENT_STEP is the failing step; only these fixed codes are
# ever assigned, and scripts/deploy_channel.sh turns the value into the
# allowlisted YGGDRASIL_DEPLOY_FAILURE_REASON marker. Set inline (no wrapper) so
# the caller's errexit semantics inside the producer stay exactly as before.
INSTANCE_STATE_DEPLOYMENT_STEP=""
prepare_instance_state_deployment() {
  INSTANCE_STATE_DEPLOYMENT_STEP=configuration
  local compose_function="$1"
  local channel="$2"
  local channel_env_file="${3:-}"
  local preparation_mode="${4:-ordinary}"
  local inventory_python="${PYTHON:-python3}"
  case "${preparation_mode}:${channel}" in
    ordinary:*) ;;
    test-dormant-ownership:test) inventory_python="${test_native_python:?native interpreter required}" ;;
    *) return 78 ;;
  esac
  local legacy_path=""
  local inventory_path="${INSTANCE_LEGACY_OWNER_INVENTORY_PATH:-/app/instance-ownership/legacy-owner-inventory.json}"
  local quiescence_inventory_path="/app/instance-ownership/deployment-quiescence-inventory.json"
  local backup_root="${INSTANCE_STATE_BACKUP_PATH:-/app/instance-ownership/backups/${channel}/latest}"
  local restore_root="${INSTANCE_STATE_RESTORE_PATH:-}"
  local runtime_uid="${LOCAL_UID:-$(id -u)}"
  local runtime_gid="${LOCAL_GID:-$(id -g)}"
  local runtime_user="${runtime_uid}:${runtime_gid}"
  local repo_root inventory_helper controller_pid controller_start_token
  local inventory_host_path owner_inventory_host_path inventory_rc owner_inventory_sha256
  local quiescence_inventory_host_target_path owner_inventory_host_target_path
  local principal_attempt_id principal_receipt_path principal_receipt_host_path
  local receipt_verify_rc
  local native_producer
  local principal_loopback_flag=""
  local mvr05_stop_services
  local -a mvr05_stop_service_args
  local mvr05_effective_compose_path mvr05_fence_plan_host_path mvr05_fence_plan_source_path
  local -a native_inventory_args=()
  if ! legacy_path="$(_instance_state_deployment_effective_legacy_path \
    "${channel}" "${channel_env_file}")"; then
    return 78
  fi
  if [ "${preparation_mode}" = test-dormant-ownership ]; then
    legacy_path="${test_native_legacy:?native legacy path required}"
    [[ "${legacy_path}" = /* ]] || return 78
  else
    _instance_state_deployment_validate_legacy_path "${channel}" "${legacy_path}" || return $?
  fi
  repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  inventory_helper="${repo_root}/scripts/instance_state_writer_inventory.py"
  controller_pid="$$"
  if [ "${preparation_mode}" = test-dormant-ownership ]; then
    controller_start_token="$("${inventory_python}" "${inventory_helper}" controller-token --pid "${controller_pid}")" || return $?
    local qualification
    qualification="$(cd "${repo_root}" && "${inventory_python}" -m app.instance.runtime deployment-qualify-native \
        --channel test --source-root "${repo_root}" --expected-revision "${test_source_revision:?reviewed revision required}" \
        --instance-state-root "${test_native_state}" --host-global-root "${INSTANCE_OWNERSHIP_HOST_STATE_DIR:?existing ownership root required}" \
        --controller-pid "${controller_pid}" --controller-start-token "${controller_start_token}" \
        --runtime-uid "${runtime_uid}" --runtime-gid "${runtime_gid}" --native-launcher "${test_native_python}" )" || return $?
    test_native_context_sha256="$("${inventory_python}" -c 'import json,sys; print(json.loads(sys.argv[1])["native_context_sha256"])' "${qualification}")" || return 78
    inventory_python=_test_dormant_native_python
    native_inventory_args=(--native-host-global-root "${INSTANCE_OWNERSHIP_HOST_STATE_DIR}")
  fi

  # The principal floor is an irreversible compatibility boundary, so merely
  # deploying a capable image never activates it. Validate the complete opt-in
  # and channel topology declaration before init, lease acquisition, or writer
  # stop; error receipts name variables/boolean state only, never env values.
  case "${MVR03_PRINCIPAL_CUTOVER:-0}" in
    0) ;;
    1)
      case "${MVR03_PRINCIPAL_LOOPBACK_LISTENER:-}" in
        0) ;;
        1) principal_loopback_flag="--loopback-listener" ;;
        *)
          echo "instance state deployment: MVR03_PRINCIPAL_LOOPBACK_LISTENER must be an explicit boolean" >&2
          return 78
          ;;
      esac
      for native_producer in \
        scripts/deploy_channel.sh \
        scripts/start_full_system.sh \
        scripts/export_runtime_env.sh; do
        if [ ! -f "${repo_root}/${native_producer}" ]; then
          echo "instance state deployment: a declared principal native producer is missing" >&2
          return 78
        fi
      done
      ;;
    *)
      echo "instance state deployment: MVR03_PRINCIPAL_CUTOVER must be a boolean" >&2
      return 78
      ;;
  esac
  # MVR-06A: the background-authority floor (registry schema v3 and
  # minimumRuntimeSchema=mvr-06) is irreversible for older images, so deploying a
  # capable image never activates it. Validate the opt-in before any stop.
  case "${MVR06_BACKGROUND_CUTOVER:-0}" in
    0|1) ;;
    *)
      echo "instance state deployment: MVR06_BACKGROUND_CUTOVER must be a boolean" >&2
      return 78
      ;;
  esac

  # The host-global state dir is resolved and prepared by the caller before
  # this producer runs (deploy_channel.sh calls prepare_instance_ownership_host_state_dir
  # ahead of prepare_instance_state_deployment); re-deriving it here would add
  # a second, unnecessary python3 dependency to this pure-delivery step.
  if [ -z "${INSTANCE_OWNERSHIP_HOST_STATE_DIR:-}" ]; then
    echo "instance state deployment: INSTANCE_OWNERSHIP_HOST_STATE_DIR must be resolved before prepare_instance_state_deployment runs" >&2
    return 78
  fi

  quiescence_inventory_host_target_path="$(
    _instance_state_deployment_host_ownership_path "${quiescence_inventory_path}"
  )" || {
    echo "instance state deployment: quiescence inventory path must live under /app/instance-ownership" >&2
    return 78
  }
  owner_inventory_host_target_path="$(
    _instance_state_deployment_host_ownership_path "${inventory_path}"
  )" || {
    echo "instance state deployment: legacy-owner inventory path must live under /app/instance-ownership" >&2
    return 78
  }
  local -a finish_args=(
    --channel "${channel}"
    --instance-state-root /app/instance-state
    --host-global-root /app/instance-ownership
    --legacy-path "${legacy_path}"
    --inventory-path "${inventory_path}"
    --backup-root "${backup_root}"
  )
  if [ -n "${restore_root}" ]; then
    finish_args+=(--restore-root "${restore_root}")
  fi
  finish_args+=(--quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json)

  # Derive and twice-stabilize every canonical dev/test/prod/native owner and
  # stopped-service config source before the init producer, host lease, channel
  # fence, writer stop, or any other deployment mutation. The stopped-window
  # validation below must reproduce this exact private baseline.
  INSTANCE_STATE_DEPLOYMENT_STEP=owner_inventory
  owner_inventory_host_path="$(mktemp "${TMPDIR:-/tmp}/agentic-pkm-owners.XXXXXX")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    return "${inventory_rc}"
  fi
  "${inventory_python}" "${inventory_helper}" produce-legacy-owners \
    --repo-root "${repo_root}" \
    --active-channel "${channel}" \
    --output "${owner_inventory_host_path}" \
    --host-global-root "${INSTANCE_OWNERSHIP_HOST_STATE_DIR}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ] || [ ! -s "${owner_inventory_host_path}" ]; then
    rm -f -- "${owner_inventory_host_path}"
    [ "${inventory_rc}" -ne 0 ] && return "${inventory_rc}"
    return 1
  fi
  if [ "${preparation_mode}" = test-dormant-ownership ]; then
    "${inventory_python}" - "${owner_inventory_host_path}" <<'PY'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as source:
    owners = json.load(source).get("owners")
if not isinstance(owners, list) or len(owners) != 1 or any(
    not isinstance(owner, dict) or owner.get("channel_id") != "test" for owner in owners
):
    raise SystemExit(78)
PY
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      rm -f -- "${owner_inventory_host_path}"
      return "${inventory_rc}"
    fi
  fi

  # The one-shot remains the sole mount-permission producer. It creates no
  # registry or ledger authority; it only makes both mounted roots private for
  # the same uid/gid used by every runtime consumer and the commands below.
  INSTANCE_STATE_DEPLOYMENT_STEP=instance_state_init
  LOCAL_UID="${runtime_uid}" LOCAL_GID="${runtime_gid}" \
    "${compose_function}" run --rm --no-deps -T instance-state-init
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=controller_identity
  # Resolve the OS start identity before claiming the durable host-global lease.
  controller_start_token="$("${inventory_python}" "${inventory_helper}" controller-token --pid "${controller_pid}")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    return "${inventory_rc}"
  fi
  inventory_host_path="$(mktemp "${TMPDIR:-/tmp}/agentic-pkm-quiescence.XXXXXX")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=deployment_begin
  # The fence is durable host-global state. If any later step fails it remains
  # installed and every upgraded consumer preflight refuses to restart.
  "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime deployment-begin \
      --channel "${channel}" \
      --instance-state-root /app/instance-state \
      --host-global-root /app/instance-ownership \
      --legacy-path "${legacy_path}" \
      --controller-pid "${controller_pid}" \
      --controller-start-token "${controller_start_token}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${inventory_host_path}"
    rm -f -- "${owner_inventory_host_path}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=fence_config
  mvr05_effective_compose_path="$(mktemp "${TMPDIR:-/tmp}/mvr05-effective-compose.XXXXXX")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  chmod 600 "${mvr05_effective_compose_path}"
  mvr05_raw_compose_path="$(mktemp "${TMPDIR:-/tmp}/mvr05-raw-compose.XXXXXX")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${mvr05_effective_compose_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  chmod 600 "${mvr05_raw_compose_path}"
  DEPLOY_COMPOSE_FENCE_CONFIG_OUTPUT="${mvr05_effective_compose_path}" \
    "${compose_function}" config --no-interpolate --no-env-resolution \
    > "${mvr05_raw_compose_path}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${mvr05_effective_compose_path}"
    rm -f -- "${mvr05_raw_compose_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  if [ ! -s "${mvr05_effective_compose_path}" ]; then
    "${inventory_python}" "${inventory_helper}" redact-compose-fence-config \
      --compose-path "${mvr05_raw_compose_path}" \
      --output "${mvr05_effective_compose_path}"
    inventory_rc=$?
  elif [ -s "${mvr05_raw_compose_path}" ]; then
    inventory_rc=92
  fi
  rm -f -- "${mvr05_raw_compose_path}"
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${mvr05_effective_compose_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  INSTANCE_STATE_DEPLOYMENT_STEP=fence_plan
  mvr05_fence_plan_host_path="${INSTANCE_OWNERSHIP_HOST_STATE_DIR}/mvr05-fence-plan-${controller_pid}.json"
  mvr05_fence_plan_source_path="$(mktemp "${TMPDIR:-/tmp}/agentic-pkm-fence-plan.XXXXXX")"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${mvr05_effective_compose_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  rm -f -- "${mvr05_fence_plan_host_path}"
  mvr05_stop_services="$(
    "${inventory_python}" "${inventory_helper}" compose-fence-plan \
      --compose-path "${mvr05_effective_compose_path}" \
      --receipt-output "${mvr05_fence_plan_source_path}"
  )"
  inventory_rc=$?
  if [ "${inventory_rc}" -eq 0 ] && [ -n "${mvr05_stop_services}" ]; then
    _instance_state_deployment_deliver_private_inventory \
      "${mvr05_fence_plan_source_path}" \
      "${mvr05_fence_plan_host_path}" \
      "${runtime_uid}" "${runtime_gid}"
    inventory_rc=$?
  fi
  rm -f -- "${mvr05_fence_plan_source_path}"
  rm -f -- "${mvr05_effective_compose_path}"
  if [ "${inventory_rc}" -ne 0 ] || [ -z "${mvr05_stop_services}" ]; then
    rm -f -- "${inventory_host_path}"
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    [ "${inventory_rc}" -ne 0 ] && return "${inventory_rc}"
    return 1
  fi
  INSTANCE_STATE_DEPLOYMENT_STEP=writer_stop
  read -r -a mvr05_stop_service_args <<< "${mvr05_stop_services}"
  "${compose_function}" stop "${mvr05_stop_service_args[@]}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${inventory_host_path}"
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=db_session_fence
  # The service-name fence is paired with a database-side assertion: no old
  # image, host process, or unclassified client may retain a live PostgreSQL
  # session when the irreversible floor is recorded. Require two consecutive
  # empty snapshots to avoid accepting a transient healthcheck gap.
  "${compose_function}" exec -T db sh -ec '
    consecutive=0
    attempts=0
    while [ "$attempts" -lt 20 ]; do
      count="$(psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "select count(*) from pg_stat_activity where pid <> pg_backend_pid() and datname = current_database() and backend_type = '\''client backend'\''")"
      if [ "$count" = 0 ]; then consecutive=$((consecutive + 1)); else consecutive=0; fi
      [ "$consecutive" -ge 2 ] && exit 0
      attempts=$((attempts + 1))
      sleep 0.1
    done
    echo "MVR-05 database session fence did not drain" >&2
    exit 75
  '
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${mvr05_fence_plan_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=writer_inventory
  # One foreground helper owns both structured Docker and native OS probes.
  # It writes no proof candidate unless two complete snapshots are identical
  # and empty; there is no shell pipeline for the helper to observe as a writer.
  "${inventory_python}" "${inventory_helper}" prove-quiescent \
    ${native_inventory_args[@]+"${native_inventory_args[@]}"} \
    --controller-pid "${controller_pid}" \
    --controller-start-token "${controller_start_token}" \
    --output "${inventory_host_path}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${inventory_host_path}"
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  INSTANCE_STATE_DEPLOYMENT_STEP=quiescence_delivery
  _instance_state_deployment_deliver_private_inventory \
    "${inventory_host_path}" "${quiescence_inventory_host_target_path}" \
    "${runtime_uid}" "${runtime_gid}"
  inventory_rc=$?
  rm -f -- "${inventory_host_path}"
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=deployment_prove
  "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime deployment-prove \
      --channel "${channel}" \
      --host-global-root /app/instance-ownership \
      --inventory-path "${quiescence_inventory_path}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=owner_inventory_recheck
  # Re-read every owner/config producer after all writers are stopped and the
  # lease-bound quiescence proof is durable. Any missing or changed source
  # aborts while the durable fence remains installed; only an exact match may
  # become the drained inventory consumed by finish.
  "${inventory_python}" "${inventory_helper}" validate-legacy-owners \
    --repo-root "${repo_root}" \
    --active-channel "${channel}" \
    --inventory "${owner_inventory_host_path}" \
    --output "${owner_inventory_host_path}" \
    --host-global-root "${INSTANCE_OWNERSHIP_HOST_STATE_DIR}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    rm -f -- "${owner_inventory_host_path}"
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  _instance_state_deployment_deliver_private_inventory \
    "${owner_inventory_host_path}" "${owner_inventory_host_target_path}" \
    "${runtime_uid}" "${runtime_gid}"
  inventory_rc=$?
  rm -f -- "${owner_inventory_host_path}"
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  INSTANCE_STATE_DEPLOYMENT_STEP=owner_proof_binding
  if [ "${preparation_mode}" = test-dormant-ownership ]; then
    owner_inventory_sha256="$("${inventory_python}" - "${owner_inventory_host_target_path}" <<'PY'
import hashlib
import sys
with open(sys.argv[1], "rb") as source:
    print(hashlib.sha256(source.read()).hexdigest())
PY
    )" || return $?
    "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime deployment-bind-owner-proof \
        --channel test --instance-state-root /app/instance-state \
        --host-global-root /app/instance-ownership --owner-receipt-path "${inventory_path}" \
        --expected-owner-receipt-sha256 "${owner_inventory_sha256}" \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json || return $?
    # Deliberately retain the actual live controller, lease and restart fence.
    # No principal/scalar cutover, floor, migration, finish or startup follows.
    return 0
  fi
  # Explicit MVR-03 authority transition. One runtime process records the floor
  # and then bootstraps the role, keeping the attempt-local floor receipt out of
  # caller-controlled flags. It consumes MVR-01B's proved lease, quiescence proof,
  # and drained owner inventory; it never adds a second drain/probe mechanism.
  # Before any role record commits, a bootstrap failure compensates only a floor
  # advanced by this in-process attempt. A numeric child status is never a clean
  # failure receipt: Compose itself can return the same code. Only a private,
  # HMAC-authenticated receipt bound to this attempt and proved lease may release
  # the stopped window. Missing/stale/invalid receipts and signals preserve it.
  INSTANCE_STATE_DEPLOYMENT_STEP=principal_cutover
  if [ "${MVR03_PRINCIPAL_CUTOVER:-0}" = "1" ]; then
    principal_attempt_id="$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      echo "instance state deployment: principal cutover attempt creation failed" >&2
      return "${inventory_rc}"
    fi
    principal_receipt_path="/app/instance-ownership/principal-cutover-clean-failure-${principal_attempt_id}.json"
    principal_receipt_host_path="$(_instance_state_deployment_host_ownership_path "${principal_receipt_path}")" || {
      echo "instance state deployment: principal cutover receipt path is invalid" >&2
      return 78
    }
    rm -f -- "${principal_receipt_host_path}"
    "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime principal-cutover \
        --channel "${channel}" \
        --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
        --host-global-root /app/instance-ownership \
        --inventory-path "${inventory_path}" \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
        --compose-base /run/scalar-rollback-policy/docker-compose.yaml \
        --native-producer-root /run/principal-fence-native-producers \
        --attempt-id "${principal_attempt_id}" \
        --clean-failure-receipt-path "${principal_receipt_path}" \
        --existing-install \
        --consumer bootstrap-init \
        ${principal_loopback_flag:+"${principal_loopback_flag}"}
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
        python -m app.instance.runtime principal-verify-cutover-clean-failure \
          --channel "${channel}" \
          --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
          --host-global-root /app/instance-ownership \
          --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
          --attempt-id "${principal_attempt_id}" \
          --clean-failure-receipt-path "${principal_receipt_path}"
      receipt_verify_rc=$?
      rm -f -- "${principal_receipt_host_path}"
      if [ "${receipt_verify_rc}" -ne 0 ]; then
        echo "instance state deployment: principal cutover requires stopped-window repair" >&2
        return "${inventory_rc}"
      fi
      _release_abandoned_instance_state_deployment_lease \
        "${compose_function}" "${channel}" "${runtime_user}" \
        "${controller_pid}" "${controller_start_token}"
      return "${inventory_rc}"
    fi
  fi

  # An explicit scalar fork is imported only while the host-global lease,
  # restart fence, stopped-writer proof, and drained-owner receipt are live.
  # Ordinary deployments never infer a scalar fork.
  INSTANCE_STATE_DEPLOYMENT_STEP=scalar_roll_forward
  if [ -n "${MVR01C_ROLL_FORWARD_LEGACY_PATH:-}" ]; then
    if [ "${MVR01C_ROLL_FORWARD_LEGACY_PATH}" != "/app/scalar-rollback/app-local.md" ]; then
      echo "MVR-01C roll-forward source must be the governed scalar volume" >&2
      _release_abandoned_instance_state_deployment_lease \
        "${compose_function}" "${channel}" "${runtime_user}" \
        "${controller_pid}" "${controller_start_token}"
      return 78
    fi
    "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime scalar-rollback-roll-forward \
        --channel "${channel}" \
        --instance-state-root /app/instance-state \
        --host-global-root /app/instance-ownership \
        --legacy-path "${MVR01C_ROLL_FORWARD_LEGACY_PATH}" \
        --inventory-path "${inventory_path}" \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      _release_abandoned_instance_state_deployment_lease \
        "${compose_function}" "${channel}" "${runtime_user}" \
        "${controller_pid}" "${controller_start_token}"
      return "${inventory_rc}"
    fi
  fi

  # MVR-01C is an explicit authority cutover, never an inferred side effect of
  # deploying the capable image. Keep the deployment lease, restart fence,
  # stopped-writer proof, and drained-owner receipt live through the one atomic
  # authority commit; only deployment-finish may clear that stopped window.
  INSTANCE_STATE_DEPLOYMENT_STEP=authority_cutover
  if [ -n "${MVR01C_ROLLBACK_VAULT_BINDING_ID:-}" ] || [ -n "${MVR01C_ROLLBACK_VAULT_ROOT:-}" ]; then
    if [ -z "${MVR01C_ROLLBACK_VAULT_BINDING_ID:-}" ] || [ -z "${MVR01C_ROLLBACK_VAULT_ROOT:-}" ]; then
      echo "MVR-01C cutover requires both rollback binding and root" >&2
      _release_abandoned_instance_state_deployment_lease \
        "${compose_function}" "${channel}" "${runtime_user}" \
        "${controller_pid}" "${controller_start_token}"
      return 78
    fi
    "${compose_function}" run --rm --no-deps -T \
      --volume "${MVR01C_ROLLBACK_VAULT_ROOT}:/app/selected-vault:ro" \
      --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime authority-cutover \
        --channel "${channel}" \
        --instance-state-root /app/instance-state \
        --host-global-root /app/instance-ownership \
        --rollback-vault-binding-id "${MVR01C_ROLLBACK_VAULT_BINDING_ID}" \
        --selected-root /app/selected-vault \
        --compose-base /run/scalar-rollback-policy/docker-compose.yaml \
        --compose-overlay /run/scalar-rollback-policy/docker-compose.scalar-rollback.yml \
        --gateway-config /run/scalar-rollback-policy/nginx.conf \
        --native-launcher /app/scripts/scalar_rollback_native.sh \
        --inventory-path "${inventory_path}" \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      _release_abandoned_instance_state_deployment_lease \
        "${compose_function}" "${channel}" "${runtime_user}" \
        "${controller_pid}" "${controller_start_token}"
      return "${inventory_rc}"
    fi
  fi

  # MVR-05A8: after every fallible stopped-window precondition above has
  # completed, seal scalar rollback immediately before finalization can permit
  # the first binding-keyed migration or restarted runtime write.
  # MVR-01C may bind the owner receipt to the same proof, so hash only after
  # every stopped-window consumer that can replace those receipt bytes.
  INSTANCE_STATE_DEPLOYMENT_STEP=floor_record
  if owner_inventory_sha256="$(
    "${PYTHON:-python3}" - "${owner_inventory_host_target_path}" <<'PY'
import hashlib
import sys

digest = hashlib.sha256()
with open(sys.argv[1], "rb") as source:
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY
  )"; then
    :
  else
    inventory_rc=$?
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime mvr05-record-floor \
      --channel "${channel}" \
      --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
      --host-global-root /app/instance-ownership \
      --legacy-path "${legacy_path}" \
      --inventory-path "${inventory_path}" \
      --inventory-sha256 "${owner_inventory_sha256}" \
      --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
      --fence-plan "/app/instance-ownership/mvr05-fence-plan-${controller_pid}.json"
  inventory_rc=$?
  rm -f -- "${mvr05_fence_plan_host_path}"
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  # SETTINGS-05A uses the same proved, writer-stopped deployment window but a
  # dedicated producer: generic deployment finalization and older test fixtures
  # must not silently acquire this compatibility floor.
  # Write pending only after every caught pre-install check has succeeded and
  # immediately before the installer may commit the floor. A crash or an
  # ambiguous installer failure preserves pending; a proven earlier failure
  # never creates compatibility evidence for a floor that could not exist.
  INSTANCE_STATE_DEPLOYMENT_STEP=settings_rebind_floor
  _write_settings_rebind_floor_receipt "${channel}" pending
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime settings-rebind-install-dormant \
      --channel "${channel}" \
      --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
      --host-global-root /app/instance-ownership \
      --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi
  _write_settings_rebind_floor_receipt "${channel}" installed
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    _release_abandoned_instance_state_deployment_lease \
      "${compose_function}" "${channel}" "${runtime_user}" \
      "${controller_pid}" "${controller_start_token}"
    return "${inventory_rc}"
  fi

  # MVR-06A runs last in the same proved stopped window, after the MVR-03
  # principal and the MVR-05 floor it is delegated from and advances. The
  # command compensates its own pre-intent failures, but this wrapper cannot
  # tell a compensated failure from an ambiguous one, so every failure keeps
  # the window stopped for an operator rerun or explicit deployment-release.
  INSTANCE_STATE_DEPLOYMENT_STEP=background_cutover
  if [ "${MVR06_BACKGROUND_CUTOVER:-0}" = "1" ]; then
    "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime background-authority-cutover \
        --channel "${channel}" \
        --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
        --host-global-root /app/instance-ownership \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
        --bootstrap-kind existing-install \
        --consumer bootstrap-init
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      echo "instance state deployment: background authority cutover requires stopped-window repair" >&2
      return "${inventory_rc}"
    fi
    # MVR-06B: in the same stopped window, retire the #3163 picker bridge into the
    # singleton/explicit-empty background supervisor (one atomic registry generation;
    # idempotent once complete). A failure leaves the bridge authoritative.
    "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
      python -m app.instance.runtime background-supervisor-handoff \
        --channel "${channel}" \
        --registry-path /app/instance-state/agentic-pkm/vault-registry.md \
        --host-global-root /app/instance-ownership \
        --quiescence-proof-path /app/instance-ownership/deployment-quiescence-proof.json \
        --consumer bootstrap-init
    inventory_rc=$?
    if [ "${inventory_rc}" -ne 0 ]; then
      echo "instance state deployment: background supervisor handoff requires stopped-window repair" >&2
      return "${inventory_rc}"
    fi
  fi

  INSTANCE_STATE_DEPLOYMENT_STEP=deployment_finish
  "${compose_function}" run --rm --no-deps -T --user "${runtime_user}" instance-state-init \
    python -m app.instance.runtime deployment-finish \
      "${finish_args[@]}"
  inventory_rc=$?
  if [ "${inventory_rc}" -ne 0 ]; then
    return "${inventory_rc}"
  fi
  INSTANCE_STATE_DEPLOYMENT_STEP=""
}
