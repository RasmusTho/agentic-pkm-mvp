#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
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

# The companion smoke is a browser check and needs no database. The repository's
# pytest guard refuses any session whose inherited database selectors look like
# production (tests/conftest.py, #4573), and the native PROD deploy worker
# exports the credential-free PROD DSN to every child. Run these pytest calls
# without inherited database selectors so the guard sees no database target.
companion_smoke_pytest() {
  local name
  local -a scrub=()
  while IFS= read -r name; do
    case "${name}" in
      DATABASE_URL|DB_DSN|BUILDEROPS_DATABASE_URL|DATABASE_PASSWORD_FILE|PKM_DB_*|POSTGRES_*|PG*)
        scrub+=(-u "${name}")
        ;;
    esac
  done < <(compgen -e)
  env ${scrub[@]+"${scrub[@]}"} "${PYTHON}" -m pytest "$@"
}

preflight() {
  "${PYTHON}" -c '
import sys

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print(
        "companion UI browser preflight: playwright package is not installed",
        file=sys.stderr,
    )
    raise SystemExit(86)

try:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        browser.close()
except Exception:
    print(
        "companion UI browser preflight: Playwright Chromium runtime is unavailable",
        file=sys.stderr,
    )
    raise SystemExit(86)
'

  # Offline, pre-mutation proof that the actual post-deploy smoke command
  # (`python -m pytest tests/companion_ui/test_companion_ui_live_smoke.py -q`)
  # can import and start. Collection only — never runs the live smoke itself
  # and never requires a running gateway.
  #
  # Expected offline outcomes, and only these, pass:
  #   - exit 0: tests collected (COMPANION_UI_SMOKE_URL happens to be set);
  #   - exit 5 WITH a `SKIPPED` summary marker (`-ra`): the module imported
  #     and hit its intentional module-level self-skip because
  #     COMPANION_UI_SMOKE_URL is unset.
  # A bare exit 5 without the skip marker means the module was never proved
  # importable — an emptied/broken-but-importable smoke module, or inherited
  # pytest selection options (e.g. PYTEST_ADDOPTS --ignore/-k) deselecting it
  # — and must fail loud pre-mutation, exactly like a missing pytest or an
  # import error (any other nonzero exit).
  local pytest_status=0 collect_output
  collect_output="$(companion_smoke_pytest \
    "${ROOT}/tests/companion_ui/test_companion_ui_live_smoke.py" \
    --collect-only -q -ra 2>&1)" || pytest_status=$?
  case "${pytest_status}" in
    0)
      ;;
    5)
      # A short-circuiting grep can SIGPIPE printf and fail under pipefail.
      if [[ "${collect_output}" != *SKIPPED* ]]; then
        printf '%s\n' "${collect_output}" >&2
        echo "companion UI pytest smoke preflight: tests/companion_ui/test_companion_ui_live_smoke.py collected nothing without its intentional COMPANION_UI_SMOKE_URL self-skip (emptied smoke module or inherited pytest selection options; pytest exit 5)" >&2
        return 86
      fi
      ;;
    *)
      printf '%s\n' "${collect_output}" >&2
      echo "companion UI pytest smoke preflight: pytest could not collect tests/companion_ui/test_companion_ui_live_smoke.py (pytest missing or the live-smoke module failed to import; pytest exit ${pytest_status})" >&2
      return 86
      ;;
  esac
}

run_channel() {
  local channel="$1" url expected_sha pin_file
  case "${channel}" in
    dev) url="${COMPANION_UI_DEV_SMOKE_URL:-http://127.0.0.1:8111/}" ;;
    test) url="${COMPANION_UI_TEST_SMOKE_URL:-http://127.0.0.1:8112/}" ;;
    prod) url="${COMPANION_UI_PROD_SMOKE_URL:-http://127.0.0.1:8113/}" ;;
    *) echo "unknown channel: ${channel}" >&2; return 2 ;;
  esac
  expected_sha="${COMPANION_UI_EXPECTED_SHA:-}"
  if [ -z "${expected_sha}" ]; then
    pin_file="${ROOT}/config/deploy/${channel}.env"
    if [ -f "${pin_file}" ]; then
      expected_sha="$(awk -F= '/^APP_IMAGE_TAG=/{print $2; exit}' "${pin_file}")"
    fi
  fi
  if [ -z "${expected_sha}" ]; then
    echo "missing expected deployed SHA for ${channel} smoke" >&2
    return 2
  fi
  echo "[companion-ui:${channel}] post-deploy smoke ${url}"
  (
    cd "${ROOT}" || exit 1
    COMPANION_UI_SMOKE_URL="${url}" \
    COMPANION_UI_EXPECTED_CHANNEL="${channel}" \
    COMPANION_UI_EXPECTED_SHA="${expected_sha}" \
    companion_smoke_pytest tests/companion_ui/test_companion_ui_live_smoke.py -q
  )
}

target="${1:-all}"
case "${target}" in
  preflight)
    preflight
    ;;
  all)
    run_channel dev
    run_channel test
    run_channel prod
    ;;
  dev|test|prod)
    run_channel "${target}"
    ;;
  *)
    echo "usage: $0 [preflight|dev|test|prod|all]" >&2
    exit 2
    ;;
esac
