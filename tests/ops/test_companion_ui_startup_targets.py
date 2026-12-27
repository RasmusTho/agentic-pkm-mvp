"""
Contract tests for the canonical Companion UI operator startup/doctor
commands (Issues #1358 / #1359 / #1360).

These mirror tests/ops/test_release_channel_startup_targets.py: they read the
Makefile and the channel startup scripts directly and assert the canonical
operator surface, channel binding, vault guard, ports, and safe UI-port
handling. The timeout wiring test resolves real Docker Compose into the UI
entrypoint; other cases need no Docker, runtime, or real vault.

Per-channel coverage is added as each sibling issue ships:
  - dev/Niflheim  : #1358 (this file's dev cases + shared library cases)
  - test/Bifröst  : #1359
  - prod/Midgård  : #1360
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
SHARED_LIB = REPO_ROOT / "scripts" / "lib" / "companion_ui_startup.sh"
DEV_START = REPO_ROOT / "scripts" / "dev" / "start_niflheim_ui.sh"
DEV_DOCTOR = REPO_ROOT / "scripts" / "dev" / "dev_ui_doctor.sh"
TEST_START = REPO_ROOT / "scripts" / "test" / "start_bifrost_ui.sh"
TEST_DOCTOR = REPO_ROOT / "scripts" / "test" / "test_ui_doctor.sh"
PROD_START = REPO_ROOT / "scripts" / "prod" / "start_midgard_ui.sh"
PROD_DOCTOR = REPO_ROOT / "scripts" / "prod" / "prod_ui_doctor.sh"


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose is required")
@pytest.mark.parametrize(
    "channel,override,expected_timeout",
    [
        (None, None, 2.0),
        (None, "9.0", 9.0),
        ("dev", None, 30.0),
        ("test", None, 30.0),
        ("prod", None, 2.0),
    ],
)
def test_managed_companion_ui_timeout_reaches_runtime(
    tmp_path: Path,
    monkeypatch,
    channel: str | None,
    override: str | None,
    expected_timeout: float,
) -> None:
    """Resolve managed Compose into the real entrypoint's config and client."""
    from companion_ui.workspace import serve_dev_page
    from companion_ui.workspace.workspace_http_client import WorkspaceHttpClient

    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(tmp_path),
        "WATCHER_RUNTIME_ENV_FILE": "/dev/null",
    }
    if override is not None:
        env["COMPANION_API_TIMEOUT_SECONDS"] = override
    command = [
        "docker", "compose", "--env-file", "/dev/null",
        "-f", str(REPO_ROOT / "docker-compose.yaml"),
    ]
    if channel is not None:
        command.extend(["-f", str(REPO_ROOT / f"docker-compose.{channel}.yml")])
    # Resolve all interpolation/merging, without reading other services' env files.
    command.extend(["config", "--no-env-resolution", "--format", "json"])
    result = subprocess.run(
        command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True,
    )
    ui_env = json.loads(result.stdout)["services"]["companion-ui"]["environment"]
    assert float(ui_env["COMPANION_API_TIMEOUT_SECONDS"]) == expected_timeout
    if channel == "prod":
        # Production's distinct entrypoint retains its existing client default;
        # this leaf proves only its inherited Compose configuration stays 2.0.
        return
    monkeypatch.delenv("COMPANION_ASK_TIMEOUT_SECONDS", raising=False)
    for key, value in ui_env.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "0")
    observed = []

    def inspect_startup(server) -> None:
        observed.append(server.RequestHandlerClass)
        server.server_close()

    monkeypatch.setattr(
        serve_dev_page.CompanionThreadingHTTPServer, "serve_forever", inspect_startup,
    )
    serve_dev_page.main()
    handler = observed[0]
    assert isinstance(handler._client, WorkspaceHttpClient)
    assert handler._client._timeout == expected_timeout
    assert handler._client._base_url == ui_env["COMPANION_API_BASE_URL"]
    assert handler._ask_timeout_seconds == 120.0
    assert handler._post_timeout_override(handler, "/api/companion/capture") == (
        120.0 if channel in {"dev", "test"} else None
    )


def _makefile_target_body(makefile_text: str, target_name: str) -> str | None:
    pattern = re.compile(
        rf"^{re.escape(target_name)}\s*:.*?(?=\n\S|\Z)",
        re.DOTALL | re.MULTILINE,
    )
    match = pattern.search(makefile_text)
    return match.group(0) if match else None


def _bash_syntax_ok(path: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        ["bash", "-n", str(path)],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0, proc.stderr


def _load_private_guard_config(tmp_path: Path, channel: str, env_text: str = "") -> tuple[str, str]:
    """Load a channel's private override in an isolated minimal repo fixture."""
    lib_dir = tmp_path / "scripts" / "lib"
    lib_dir.mkdir(parents=True)
    for name in ("companion_ui_startup.sh", "load_env_defaults.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / "lib" / name, lib_dir / name)
    shutil.copy2(REPO_ROOT / "scripts/compose_env.py", lib_dir.parent / "compose_env.py")
    if env_text:
        (tmp_path / f".env.{channel}.local").write_text(env_text, encoding="utf-8")

    proc = subprocess.run(
        [
            "bash",
            "-c",
            """
source "$1/scripts/lib/companion_ui_startup.sh"
CUI_TEST_ROOT="$1"
cui_repo_root() { printf '%s\\n' "$CUI_TEST_ROOT"; }
CUI_CHANNEL="$2"
CUI_DEFAULT_EXPECTED_VAULT_PATTERN="$3"
CUI_DEFAULT_EXPECTED_VAULT_LABEL="$4"
cui_load_channel_env
printf '%s\\n%s\\n' "$CUI_EXPECTED_VAULT_PATTERN" "$CUI_EXPECTED_VAULT_LABEL"
""",
            "bash",
            str(tmp_path),
            channel,
            "midg(å|a)rd",
            "Midgård/Midgard",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return tuple(proc.stdout.strip().splitlines()[-2:])  # type: ignore[return-value]


# ── shared library (delivered by #1358, reused by #1359 / #1360) ──────────────


def test_shared_library_exists_and_is_valid_bash() -> None:
    """The channel-agnostic Companion UI startup library must exist and parse.

    Verify: Issue #1358 AC1 —
      tests/ops/test_companion_ui_startup_targets.py::test_shared_library_exists_and_is_valid_bash
    """
    assert SHARED_LIB.is_file(), (
        "scripts/lib/companion_ui_startup.sh is required as the shared helper "
        "for the canonical Companion UI startup/doctor commands (Issue #1358)."
    )
    ok, err = _bash_syntax_ok(SHARED_LIB)
    assert ok, f"companion_ui_startup.sh failed `bash -n`:\n{err}"


def test_shared_library_refuses_to_kill_unrelated_processes() -> None:
    """Stale UI-port handling must target only Companion UI listeners.

    Verify: Issue #1358 AC6 —
      tests/ops/test_companion_ui_startup_targets.py::test_shared_library_refuses_to_kill_unrelated_processes
    """
    text = SHARED_LIB.read_text(encoding="utf-8")
    # The guard identifies Companion UI listeners specifically...
    assert "serve_(dev|production)_page" in text or "serve_dev_page" in text, (
        "Shared library must identify Companion UI listeners specifically "
        "before killing a UI-port holder (Issue #1358 AC6)."
    )
    # ...and explicitly refuses to kill a non-Companion holder.
    assert re.search(r"non-Companion", text), (
        "Shared library must refuse to kill a non-Companion process holding "
        "the UI port and fail with instructions instead (Issue #1358 AC6)."
    )


def test_shared_library_doctor_is_read_only() -> None:
    """The doctor entry point must not start services or mutate state.

    Verify: Issue #1358 AC7 —
      tests/ops/test_companion_ui_startup_targets.py::test_shared_library_doctor_is_read_only
    """
    text = SHARED_LIB.read_text(encoding="utf-8")
    doctor = re.search(r"cui_run_doctor\(\)\s*\{.*?\n\}", text, re.DOTALL)
    assert doctor is not None, "cui_run_doctor function not found in shared library."
    body = doctor.group(0)
    assert "cui_start_runtime" not in body, (
        "Doctor must not start the runtime (read-only requirement, Issue #1358 AC7)."
    )
    assert "cui_start_ui" not in body, (
        "Doctor must not start the Companion UI (read-only requirement, Issue #1358 AC7)."
    )


def test_shared_library_defaults_to_loopback_bind() -> None:
    """Unset CUI_BIND_LAN must keep the browser UI on loopback by default.

    Verify: Issue #1962 AC1 —
      tests/ops/test_companion_ui_startup_targets.py::test_shared_library_defaults_to_loopback_bind
    """
    text = SHARED_LIB.read_text(encoding="utf-8")
    assert "CUI_BIND_LAN=1" in text
    assert "${CUI_BIND_LAN:-0}" in text, (
        "Shared library must treat unset CUI_BIND_LAN as loopback default (Issue #1962)."
    )
    assert 'host="127.0.0.1"' in text
    assert "loopback default" in text
    assert "CUI_BIND_LAN:-1" not in text
    assert "server/LAN default" not in text


def test_companion_ui_lan_bind_requires_explicit_opt_in() -> None:
    """LAN/Tailscale binding must require CUI_BIND_LAN=1, not HOST.

    Verify: Issue #1962 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_companion_ui_lan_bind_requires_explicit_opt_in
    """
    text = SHARED_LIB.read_text(encoding="utf-8")
    assert 'if [ "${CUI_BIND_LAN:-0}" = "1" ]; then' in text
    assert 'host="0.0.0.0"' in text
    assert "LAN/Tailscale UAT explicitly requested" in text
    assert 'if [ -n "${HOST:-}" ]; then' not in text
    assert 'host="${HOST}"' not in text
    assert "HOST explicitly set" not in text


# ── dev / Niflheim (#1358) ────────────────────────────────────────────────────


def test_dev_ui_make_targets_exist_and_delegate() -> None:
    """make dev-ui and make dev-ui-doctor must exist and call the scripts.

    Verify: Issue #1358 AC1 / AC7 —
      tests/ops/test_companion_ui_startup_targets.py::test_dev_ui_make_targets_exist_and_delegate
    """
    text = MAKEFILE.read_text(encoding="utf-8")
    start = _makefile_target_body(text, "dev-ui")
    doctor = _makefile_target_body(text, "dev-ui-doctor")
    assert start is not None, "Makefile is missing the canonical 'dev-ui' target (Issue #1358)."
    assert doctor is not None, "Makefile is missing the 'dev-ui-doctor' target (Issue #1358)."
    assert "scripts/dev/start_niflheim_ui.sh" in start, (
        "'dev-ui' must delegate to scripts/dev/start_niflheim_ui.sh (Issue #1358)."
    )
    assert "scripts/dev/dev_ui_doctor.sh" in doctor, (
        "'dev-ui-doctor' must delegate to scripts/dev/dev_ui_doctor.sh (Issue #1358)."
    )


def test_dev_scripts_exist_and_are_valid_bash() -> None:
    """The dev startup and doctor scripts must exist and parse.

    Verify: Issue #1358 AC1 / AC7 —
      tests/ops/test_companion_ui_startup_targets.py::test_dev_scripts_exist_and_are_valid_bash
    """
    for path in (DEV_START, DEV_DOCTOR):
        assert path.is_file(), f"{path.relative_to(REPO_ROOT)} is required (Issue #1358)."
        ok, err = _bash_syntax_ok(path)
        assert ok, f"{path.name} failed `bash -n`:\n{err}"


def test_dev_start_binds_niflheim_channel_and_ports() -> None:
    """The dev start script must bind PKM dev channel, Niflheim guard, and ports.

    Verify: Issue #1358 AC2 / AC3 / AC5 —
      tests/ops/test_companion_ui_startup_targets.py::test_dev_start_binds_niflheim_channel_and_ports
    """
    text = DEV_START.read_text(encoding="utf-8")
    assert re.search(r'CUI_CHANNEL=["\']?dev["\']?', text), "dev start must set CUI_CHANNEL=dev."
    assert "nife?lheim" in text, (
        "dev start must guard the resolved vault against Niflheim/Nifelheim (Issue #1358 AC2)."
    )
    assert re.search(r'CUI_API_PORT=["\']?18001["\']?', text), "dev API port must be 18001 (AC3)."
    assert re.search(r'CUI_UI_PORT=["\']?8111["\']?', text), "dev UI port must be 8111 (AC5)."
    assert "companion_ui.workspace.serve_dev_page" in text, (
        "dev start must launch the Companion UI dev page module (Issue #1358)."
    )
    assert "pkm-dev" in text, "dev start must target the pkm-dev compose project."


def test_dev_start_defaults_to_lan_bind() -> None:
    """The dev/Niflheim launcher must default CUI_BIND_LAN=1 for Tailscale UAT.

    The shared library defaults to loopback (test/prod), but the dev launcher
    must opt into LAN binding so the UI is reachable over Tailscale unless the
    operator forces loopback with CUI_BIND_LAN=0.
    """
    text = DEV_START.read_text(encoding="utf-8")
    assert re.search(r'\{CUI_BIND_LAN:=1\}', text), (
        "dev start must default CUI_BIND_LAN=1 (e.g. `: \"${CUI_BIND_LAN:=1}\"`)."
    )
    assert "export CUI_BIND_LAN" in text, "dev start must export CUI_BIND_LAN to the launcher."


@pytest.mark.parametrize(
    "vault_basename,should_match",
    [
        ("Niflheim", True),
        ("Nifelheim", True),
        ("niflheim", True),
        ("Midgård", False),
        ("Bifröst", False),
        ("PKM - Alpha", False),
    ],
)
def test_dev_vault_guard_pattern(vault_basename: str, should_match: bool) -> None:
    """The dev vault guard regex must accept Niflheim spellings and reject others.

    Verify: Issue #1358 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_dev_vault_guard_pattern
    """
    pattern = re.compile("nife?lheim")
    matched = bool(pattern.search(vault_basename.lower()))
    assert matched is should_match, (
        f"vault guard pattern match for '{vault_basename}' was {matched}, expected {should_match}."
    )


# ── test / Bifröst (#1359) ────────────────────────────────────────────────────


def test_test_ui_make_targets_exist_and_delegate() -> None:
    """make test-ui and make test-ui-doctor must exist and call the scripts.

    Verify: Issue #1359 AC1 / AC5 —
      tests/ops/test_companion_ui_startup_targets.py::test_test_ui_make_targets_exist_and_delegate
    """
    text = MAKEFILE.read_text(encoding="utf-8")
    start = _makefile_target_body(text, "test-ui")
    doctor = _makefile_target_body(text, "test-ui-doctor")
    assert start is not None, "Makefile is missing the canonical 'test-ui' target (Issue #1359)."
    assert doctor is not None, "Makefile is missing the 'test-ui-doctor' target (Issue #1359)."
    assert "scripts/test/start_bifrost_ui.sh" in start, (
        "'test-ui' must delegate to scripts/test/start_bifrost_ui.sh (Issue #1359)."
    )
    assert "scripts/test/test_ui_doctor.sh" in doctor, (
        "'test-ui-doctor' must delegate to scripts/test/test_ui_doctor.sh (Issue #1359)."
    )


def test_test_scripts_exist_and_are_valid_bash() -> None:
    """The test startup and doctor scripts must exist and parse.

    Verify: Issue #1359 AC1 / AC5 —
      tests/ops/test_companion_ui_startup_targets.py::test_test_scripts_exist_and_are_valid_bash
    """
    for path in (TEST_START, TEST_DOCTOR):
        assert path.is_file(), f"{path.relative_to(REPO_ROOT)} is required (Issue #1359)."
        ok, err = _bash_syntax_ok(path)
        assert ok, f"{path.name} failed `bash -n`:\n{err}"


def test_test_start_binds_bifrost_channel_and_ports() -> None:
    """The test start script must bind the test channel, Bifröst guard, and ports.

    Verify: Issue #1359 AC2 / AC3 / AC4 —
      tests/ops/test_companion_ui_startup_targets.py::test_test_start_binds_bifrost_channel_and_ports
    """
    text = TEST_START.read_text(encoding="utf-8")
    assert re.search(r'CUI_CHANNEL=["\']?test["\']?', text), "test start must set CUI_CHANNEL=test."
    assert "bifr" in text, (
        "test start must guard the resolved vault against Bifröst/Bifrost (Issue #1359 AC2)."
    )
    assert re.search(r'CUI_API_PORT=["\']?18002["\']?', text), "test API port must be 18002."
    assert re.search(r'CUI_UI_PORT=["\']?8112["\']?', text), "test UI port must be 8112."
    assert "pkm-test" in text, "test start must target the pkm-test compose project (AC3)."
    assert "app_test" in text, "test start must report the app_test channel DB (AC3)."


@pytest.mark.parametrize(
    "vault_basename,should_match",
    [
        ("Bifröst", True),
        ("Bifrost", True),
        ("bifröst", True),
        ("Niflheim", False),
        ("Midgård", False),
        ("vault-test", False),
    ],
)
def test_test_vault_guard_pattern(vault_basename: str, should_match: bool) -> None:
    """The test vault guard regex must accept Bifröst spellings and reject others.

    Verify: Issue #1359 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_test_vault_guard_pattern
    """
    pattern = re.compile("bifr(ö|o)st")
    matched = bool(pattern.search(vault_basename.lower()))
    assert matched is should_match, (
        f"vault guard pattern match for '{vault_basename}' was {matched}, expected {should_match}."
    )


def test_channel_scripts_use_distinct_ports_and_projects() -> None:
    """Dev and test channels must not share UI/API ports or compose projects.

    Verify: Issue #1359 AC3 (channel separation) —
      tests/ops/test_companion_ui_startup_targets.py::test_channel_scripts_use_distinct_ports_and_projects
    """
    dev = DEV_START.read_text(encoding="utf-8")
    test = TEST_START.read_text(encoding="utf-8")
    assert "8111" in dev and "8112" in test, "dev/test UI ports must differ (8111 vs 8112)."
    assert "18001" in dev and "18002" in test, "dev/test API ports must differ (18001 vs 18002)."
    assert "pkm-dev" in dev and "pkm-test" in test, "dev/test compose projects must differ."


# ── prod / Midgård (#1360) ────────────────────────────────────────────────────


def test_prod_ui_make_targets_exist_and_delegate() -> None:
    """make prod-ui and make prod-ui-doctor must exist and call the scripts.

    Verify: Issue #1360 AC1 / AC6 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_ui_make_targets_exist_and_delegate
    """
    text = MAKEFILE.read_text(encoding="utf-8")
    start = _makefile_target_body(text, "prod-ui")
    doctor = _makefile_target_body(text, "prod-ui-doctor")
    assert start is not None, "Makefile is missing the canonical 'prod-ui' target (Issue #1360)."
    assert doctor is not None, "Makefile is missing the 'prod-ui-doctor' target (Issue #1360)."
    assert "scripts/prod/start_midgard_ui.sh" in start, (
        "'prod-ui' must delegate to scripts/prod/start_midgard_ui.sh (Issue #1360)."
    )
    assert "scripts/prod/prod_ui_doctor.sh" in doctor, (
        "'prod-ui-doctor' must delegate to scripts/prod/prod_ui_doctor.sh (Issue #1360)."
    )


def test_prod_scripts_exist_and_are_valid_bash() -> None:
    """The prod startup and doctor scripts must exist and parse.

    Verify: Issue #1360 AC1 / AC6 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_scripts_exist_and_are_valid_bash
    """
    for path in (PROD_START, PROD_DOCTOR):
        assert path.is_file(), f"{path.relative_to(REPO_ROOT)} is required (Issue #1360)."
        ok, err = _bash_syntax_ok(path)
        assert ok, f"{path.name} failed `bash -n`:\n{err}"


def test_prod_start_binds_midgard_channel_and_ports() -> None:
    """The prod start script must bind the prod channel, Midgård guard, and ports.

    Verify: Issue #1360 AC2 / AC4 / AC5 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_start_binds_midgard_channel_and_ports
    """
    text = PROD_START.read_text(encoding="utf-8")
    assert re.search(r'CUI_CHANNEL=["\']?prod["\']?', text), "prod start must set CUI_CHANNEL=prod."
    assert "midg" in text, (
        "prod start must guard the resolved vault against Midgård/Midgard (Issue #1360 AC2)."
    )
    assert re.search(r'CUI_API_PORT=["\']?18000["\']?', text), "prod API port must be 18000."
    assert re.search(r'CUI_UI_PORT=["\']?8113["\']?', text), "prod UI port must be 8113."
    assert "pkm-prod" in text, "prod start must target the pkm-prod compose project (AC4)."
    assert "serve_production_page" in text, (
        "prod start must launch the Companion UI production page module (Issue #1360)."
    )


def test_prod_launcher_injects_loopback_publish_declaration(tmp_path: Path) -> None:
    """Execute the canonical prod wrapper and capture its real Compose environment."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture = tmp_path / "compose-environment"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        """#!/bin/sh
case "${1:-}" in
  info)
    exit 0
    ;;
  ps)
    case "$*" in
      *name=api*) printf '%s\n' fake-api ;;
      *name=companion-ui*) printf '%s\n' fake-companion-ui ;;
    esac
    exit 0
    ;;
  inspect)
    exit 0
    ;;
  exec)
    case "$*" in
      *'ls -1'*) printf '%s\n' 0 ;;
    esac
    exit 0
    ;;
  compose)
    if [ "${2:-}" = up ]; then
      {
        printf 'bind=%s\n' "${COMPANION_UI_BIND_HOST-<unset>}"
        printf 'host_port=%s\n' "${COMPANION_UI_HOST_PORT-<unset>}"
        printf 'container_port=%s\n' "${COMPANION_UI_PORT-<unset>}"
        printf 'api_base_url=%s\n' "${COMPANION_UI_API_BASE_URL-<unset>}"
        printf 'serve_module=%s\n' "${COMPANION_UI_SERVE_MODULE-<unset>}"
        printf 'environment=%s\n' "${PKM_ENVIRONMENT-<unset>}"
        printf 'compose_file=%s\n' "${COMPOSE_FILE-<unset>}"
        printf 'compose_project=%s\n' "${COMPOSE_PROJECT_NAME-<unset>}"
      } > "${DOCKER_CAPTURE}"
    fi
    exit 0
    ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_curl.chmod(0o700)
    preflight_capture = tmp_path / "preflight-invocation"
    fake_python = fake_bin / "python"
    fake_python.write_text(
        "#!/bin/sh\nprintf '%s\\n%s\\n' \"${1:-}\" \"${2:-}\" >> \"${PREFLIGHT_CAPTURE}\"\nexit 0\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o700)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}:{env['PATH']}",
            "HOME": str(tmp_path),
            "DOCKER_CAPTURE": str(capture),
            "CUI_BIND_LAN": "0",
            "CUI_HEALTH_ATTEMPTS": "1",
            # HAR-03's cold-volume readiness is an independent production
            # prerequisite. This test isolates the later gateway environment
            # handoff after that gate has already passed.
            "PYTHON": str(fake_python),
            "PREFLIGHT_CAPTURE": str(preflight_capture),
        }
    )
    env.pop("VAULT_ROOT", None)
    env.pop("VAULT_HOST_ROOT", None)

    result = subprocess.run(
        ["bash", str(PROD_START)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "bind=127.0.0.1",
        "host_port=8113",
        "container_port=8113",
        "api_base_url=http://api:8000",
        "serve_module=companion_ui.workspace.serve_production_page",
        "environment=prod",
        "compose_file=docker-compose.yaml:docker-compose.prod.yml",
        "compose_project=pkm-prod",
    ]
    assert preflight_capture.read_text(encoding="utf-8").splitlines()[:2] == [
        str(REPO_ROOT / "scripts" / "prod_devui_gateway_preflight.py"),
        str(REPO_ROOT / "docker-compose.prod.yml"),
    ]

    lan_capture = tmp_path / "lan-compose-environment"
    lan_env = dict(env)
    lan_env.update({"CUI_BIND_LAN": "1", "DOCKER_CAPTURE": str(lan_capture)})
    lan_result = subprocess.run(
        ["bash", str(PROD_START)],
        cwd=REPO_ROOT,
        env=lan_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert lan_result.returncode == 78
    assert "production Companion publication is loopback-only" in lan_result.stderr
    assert not lan_capture.exists()


def test_prod_defaults_to_safe_posture_and_gates_automation() -> None:
    """Prod must default to a safe posture and gate write/automation on an
    explicit operator acknowledgement.

    Verify: Issue #1360 AC3 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_defaults_to_safe_posture_and_gates_automation
    """
    text = PROD_START.read_text(encoding="utf-8")
    assert "PROD_UI_ENABLE_AUTOMATION" in text, (
        "prod start must require an explicit acknowledgement flag for write/automation "
        "modes (Issue #1360 AC3)."
    )
    # Default branch must turn watcher auto-exec OFF.
    assert re.search(r'CUI_WATCHER_AUTO_EXEC=["\']?0["\']?', text), (
        "prod start must default WATCHER_AUTO_EXEC to 0 (safe posture, Issue #1360 AC3)."
    )


def test_prod_doctor_checks_automation_flags() -> None:
    """The prod doctor must surface unexpectedly-enabled automation/write flags.

    Verify: Issue #1360 AC6 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_doctor_checks_automation_flags
    """
    text = PROD_DOCTOR.read_text(encoding="utf-8")
    assert "cui_extra_doctor" in text, "prod doctor must define the extra automation-flag check (AC6)."
    assert "PROD_UI_ENABLE_AUTOMATION" in text and "WATCHER_AUTO_EXEC" in text, (
        "prod doctor must inspect automation/write flags (Issue #1360 AC6)."
    )


@pytest.mark.parametrize(
    "vault_basename,should_match",
    [
        ("Midgård", True),
        ("Midgard", True),
        ("midgård", True),
        ("Niflheim", False),
        ("Bifröst", False),
        ("vault", False),
    ],
)
def test_prod_vault_guard_pattern(vault_basename: str, should_match: bool) -> None:
    """The prod vault guard regex must accept Midgård spellings and reject others.

    Verify: Issue #1360 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_vault_guard_pattern
    """
    pattern = re.compile("midg(å|a)rd")
    matched = bool(pattern.search(vault_basename.lower()))
    assert matched is should_match, (
        f"vault guard pattern match for '{vault_basename}' was {matched}, expected {should_match}."
    )


def test_vault_guard_parameterized_with_fallback(tmp_path: Path) -> None:
    """Private channel config overrides the wrapper fallback guard values.

    Verify: Issue #2893 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_vault_guard_parameterized_with_fallback
    """
    assert _load_private_guard_config(tmp_path / "fallback", "prod") == (
        "midg(å|a)rd",
        "Midgård/Midgard",
    )
    assert _load_private_guard_config(
        tmp_path / "override",
        "prod",
        "CUI_EXPECTED_VAULT_PATTERN=private-prod\n"
        "CUI_EXPECTED_VAULT_LABEL=Private production vault\n",
    ) == ("private-prod", "Private production vault")


def test_prod_vault_guard_fails_loud_without_override(tmp_path: Path) -> None:
    """The fallback prod guard still rejects a mismatched configured vault.

    Verify: Issue #2893 AC2 —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_vault_guard_fails_loud_without_override
    """
    lib_dir = tmp_path / "scripts" / "lib"
    lib_dir.mkdir(parents=True)
    for name in ("companion_ui_startup.sh", "load_env_defaults.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / "lib" / name, lib_dir / name)
    proc = subprocess.run(
        [
            "bash",
            "-c",
            """
source "$1/scripts/lib/companion_ui_startup.sh"
CUI_TEST_ROOT="$1"
cui_repo_root() { printf '%s\\n' "$CUI_TEST_ROOT"; }
CUI_CHANNEL=prod
CUI_DEFAULT_EXPECTED_VAULT_PATTERN='midg(å|a)rd'
CUI_DEFAULT_EXPECTED_VAULT_LABEL='Midgård/Midgard'
cui_load_channel_env
VAULT_ROOT="$1/Niflheim"
cui_guard_vault_name
""",
            "bash",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "Refusing to boot the prod channel" in proc.stderr


def test_prod_uses_distinct_ports_from_dev_and_test() -> None:
    """Prod must not share UI/API ports or compose project with dev/test.

    Verify: Issue #1360 AC4 (channel separation) —
      tests/ops/test_companion_ui_startup_targets.py::test_prod_uses_distinct_ports_from_dev_and_test
    """
    prod = PROD_START.read_text(encoding="utf-8")
    assert "8113" in prod and "18000" in prod and "pkm-prod" in prod
    for token in ("8111", "8112", "18001", "18002", "pkm-dev", "pkm-test"):
        assert token not in prod, f"prod start must not reference dev/test token '{token}'."
