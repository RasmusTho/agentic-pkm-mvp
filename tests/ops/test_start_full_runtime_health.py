from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from app.instance.instance_state import InstanceStateLayout
from app.instance.runtime import InstanceRegistryRuntime
from app.instance.settings_rebind import (
    SettingsRebindRecord,
    _install_dormant_settings_rebind,
)
from app.instance.vault_registry import VaultRegistration
from tests.helpers.runtime_archive_gate import (
    assert_archive_gate_preceded_host_mutation,
    configure_ready_archive_gate,
)
from tests.helpers.runtime_start_harness import RuntimeStartHarnessTimeout, run_runtime_start
from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY


REPO_ROOT = Path(__file__).resolve().parents[2]
# This full-start fixture exercises later health/deferred-index behavior. The
# real inventory producer/finalizer is separately covered fail-loud, and traced
# fixture startup completes successfully in roughly 28-34 seconds on this host.
STARTUP_FIXTURE_TIMEOUT_SECONDS = 45


def _deferred_index_health() -> dict[str, object]:
    return {
        "ok": False,
        "required_ok": False,
        "checks": {
            "embedding_index": {
                "ok": False,
                "required": True,
                "rebuild_required": True,
                "detail": "Identity mismatch",
            }
        },
        "runtime": {
            "watcher": {"ok": True, "status": "fresh"},
            "worker": {"ok": True, "status": "fresh"},
            "db": {"ok": True, "status": "ok"},
            "llm": {"ok": True, "status": "mock"},
        },
        "suggested_actions": [
            {
                "id": "index_rebuild",
                "severity": "required",
                "message": "Embedding/index identity mismatch detected",
                "command_hint": "python -m app.cli index rebuild --profile default",
            }
        ],
    }


def _hard_failure_health() -> dict[str, object]:
    payload = _deferred_index_health()
    payload["checks"] = {
        "embedding_index": {
            "ok": False,
            "required": True,
            "rebuild_required": True,
        },
        "llm_task_routes": {
            "ok": False,
            "required": True,
            "detail": "provider route unavailable",
        },
    }
    return payload


def _write_executable(path: Path, content: str) -> None:
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_docker_bin(bin_dir: Path, health: dict[str, object]) -> None:
    health_json = json.dumps(health)
    _write_executable(
        bin_dir / "docker",
        f"""
        #!/usr/bin/env python3
        import json
        import os
        import subprocess
        import sys
        import time

        HEALTH = {health_json!r}

        def compose_args(args):
            rest = args[1:]
            while rest and rest[0].startswith("-"):
                option = rest.pop(0)
                if option in {{"--env-file", "-f", "--project-name", "-p"}} and rest:
                    rest.pop(0)
            return rest

        def emit_service_table():
            print("NAME                 SERVICE   STATUS")
            for service in ("db", "api", "worker", "watcher"):
                print(f"pkm-dev-{{service}}-1    {{service}}   running")

        args = sys.argv[1:]
        observation_path = os.environ.get("STARTUP_HARNESS_ENV_OBSERVATION")
        if observation_path:
            with open(observation_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({{
                    key: os.environ.get(key) for key in (
                        "UNEXPECTED_FIELD", "TTS_ENABLED", "MVR03_PRINCIPAL_LOOPBACK_LISTENER",
                        "MVR03_PRINCIPAL_CUTOVER"
                    )
                }}) + "\\n")
        progress_path = os.environ.get("STARTUP_HARNESS_PROGRESS_PATH")
        if progress_path:
            with open(progress_path, "a", encoding="utf-8") as handle:
                handle.write(f"docker {{' '.join(args)}}\\n")
        if not args:
            raise SystemExit(0)
        if args[0] == "info":
            raise SystemExit(0)
        if args[0] == "ps":
            raise SystemExit(0)
        if args[0] == "inspect":
            print("healthy")
            raise SystemExit(0)
        if args[0] == "exec":
            cid = args[1] if len(args) > 1 else ""
            command = " ".join(args[2:])
            if "POSTGRES_USER" in command:
                print("app", end="")
            elif "POSTGRES_DB" in command:
                print("app", end="")
            elif "POSTGRES_PASSWORD" in command:
                print("app", end="")
            elif "psql" in command:
                print(" current_user | current_database ")
                print(" app          | app")
            elif "llm check" in command:
                print('{{"ok": true, "url": "mock", "latency_ms": 1}}')
            else:
                print(f"exec {{cid}}")
            raise SystemExit(0)
        if args[0] != "compose":
            raise SystemExit(0)

        rest = compose_args(args)
        if not rest:
            raise SystemExit(0)
        cmd = rest[0]
        if cmd == "config":
            print('{{"services": {{"db": {{"labels": {{"com.agentic-pkm.mvr05.db-role": "server"}}}}, "instance-state-init": {{"labels": {{"com.agentic-pkm.mvr05.db-role": "fence-controller"}}}}, "migrate": {{"command": ["/app/scripts/run_migrations.sh"], "depends_on": ["db"], "labels": {{"com.agentic-pkm.mvr05.db-role": "migration-runner"}}}}, "api": {{"depends_on": ["db"], "labels": {{"com.agentic-pkm.mvr05.db-role": "client"}}}}, "worker": {{"depends_on": ["db"], "labels": {{"com.agentic-pkm.mvr05.db-role": "client"}}}}, "watcher": {{"depends_on": ["db"], "labels": {{"com.agentic-pkm.mvr05.db-role": "client"}}}}, "heimdal-capture-watch": {{"depends_on": ["db"], "labels": {{"com.agentic-pkm.mvr05.db-role": "client"}}}}}}}}')
            raise SystemExit(0)
        if rest == ["stop", "watcher"]:
            raise SystemExit(int(os.environ.get("STARTUP_HARNESS_WATCHER_STOP_FAILURE", "0")))
        if rest == ["start", "watcher"]:
            raise SystemExit(0)
        if cmd == "up":
            raise SystemExit(0)
        if cmd == "logs":
            print("logs")
            raise SystemExit(0)
        if cmd == "ps":
            if "-q" in rest:
                service = rest[-1]
                print(f"{{service}}-cid")
            else:
                emit_service_table()
            raise SystemExit(0)
        if cmd == "exec":
            exec_rest = rest[rest.index("exec") + 1:]
            while exec_rest and exec_rest[0].startswith("-"):
                exec_rest.pop(0)
            service = exec_rest[0] if exec_rest else ""
            command = " ".join(exec_rest[1:])
            if service == "api" and "app.cli health --json" in command:
                print("health prelude")
                print(HEALTH)
                raise SystemExit(0 if json.loads(HEALTH).get("ok") else 1)
            elif service == "api" and "app.cli status" in command:
                print("runtime status ok")
            elif service == "api" and "app.cli store stats --json" in command:
                print('{{"objects": 1, "vectors": 0}}')
            elif service == "api" and "vault-layout-ensure" in command:
                if os.environ.get("STARTUP_HARNESS_LAYOUT_SNAPSHOT"):
                    from pathlib import Path
                    Path(os.environ["STARTUP_HARNESS_LAYOUT_SNAPSHOT"]).write_bytes(
                        Path(os.environ["RUNTIME_ENV_PATH"]).read_bytes()
                    )
                gate = os.environ.get("STARTUP_HARNESS_LAYOUT_GATE")
                if gate:
                    from pathlib import Path
                    Path(gate + ".ready").touch()
                    deadline = time.monotonic() + 180
                    while not Path(gate + ".release").exists():
                        if time.monotonic() > deadline:
                            Path(gate + ".timeout").touch()
                            raise SystemExit(1)
                        time.sleep(0.02)
                if os.environ.get("STARTUP_HARNESS_LAYOUT_FAILURE") == "1":
                    raise SystemExit(1)
                if os.environ.get("STARTUP_HARNESS_LAYOUT_JSON"):
                    print(os.environ["STARTUP_HARNESS_LAYOUT_JSON"])
                    raise SystemExit(0)
                print('{{"inbox_folder": "Inbox", "system_folder": "System", "layout_note": "System/vault.layout.md"}}')
            elif service == "api" and "vault-alpha-ingest" in command:
                print('{{"ingested": 0, "skipped_locked": 0}}')
            elif service == "api" and "find /app/vault" in command:
                print("1")
            elif service == "api" and "[ -d /app/vault ]" in command:
                raise SystemExit(0)
            elif service == "api" and "read_outbox" in command:
                print("0")
            elif service == "api" and "settings-rebind-no-lifecycle" in command:
                registry_path = os.environ["STARTUP_HARNESS_SETTINGS_REBIND_REGISTRY"]
                check_only = "--check-only" in command
                if (
                    not check_only
                    and os.environ.get("STARTUP_HARNESS_REBIND_RECONCILE_FAILURE") == "1"
                ):
                    raise SystemExit(1)
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "app.instance.runtime",
                        "settings-rebind-no-lifecycle",
                        *( ["--check-only"] if check_only else [] ),
                        "--registry-path",
                        registry_path,
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                sys.stdout.write(completed.stdout)
                sys.stderr.write(completed.stderr)
                raise SystemExit(completed.returncode)
            elif service == "api" and ".startup_rw_probe" in command:
                print('{{"ok": true}}')
            else:
                print("ok")
            raise SystemExit(0)
        raise SystemExit(0)
        """,
    )


def _fake_curl_bin(bin_dir: Path, health: dict[str, object]) -> None:
    health_json = json.dumps(health)
    _write_executable(
        bin_dir / "curl",
        f"""
        #!/usr/bin/env python3
        import os
        import sys

        HEALTH = {health_json!r}
        progress_path = os.environ.get("STARTUP_HARNESS_PROGRESS_PATH")
        if progress_path:
            with open(progress_path, "a", encoding="utf-8") as handle:
                handle.write(f"curl {{' '.join(sys.argv[1:])}}\\n")
        url = next((arg for arg in reversed(sys.argv[1:]) if arg.startswith("http")), "")
        if "/api/health" in url:
            print(HEALTH)
        elif "/readyz" in url:
            print('{{"state": "ready"}}')
        elif "/search" in url:
            print('{{"results": [{{"id": "note-1"}}]}}')
        raise SystemExit(0)
        """,
    )


def _fake_inventory_python_bin(bin_dir: Path) -> None:
    _write_executable(
        bin_dir / "python3",
        f"""
        #!/usr/bin/env bash
        set -eu
        case "${{1:-}}" in
          */scripts/instance_state_writer_inventory.py)
            command="${{2:-}}"
            if [ "$command" = controller-token ]; then
              printf 'darwin:%064d\n' 0
              exit 0
            fi
            case "$command" in
              produce-legacy-owners|prove-quiescent|validate-legacy-owners)
                while [ "$#" -gt 0 ]; do
                  if [ "$1" = --output ]; then
                    printf '{{}}\n' >"$2"
                    exit 0
                  fi
                  shift
                done
                exit 2
                ;;
            esac
            ;;
        esac
        exec {sys.executable!s} "$@"
        """,
    )
    # These tests assert deferred-index startup behavior, not the independent
    # Obsidian-required policy or startup-status receipt serialization. Avoid
    # only those exact repeated inline programs; every other stdin program
    # still runs on the real interpreter, and both skipped helpers have direct
    # coverage elsewhere (as does the real inventory helper).
    _write_executable(
        bin_dir / "python",
        f"""
        #!/usr/bin/env bash
        set -eu
        if [ "${{1:-}}" = - ]; then
          program="$(cat)"
          case "$program" in
            *"from app.cli.health import _obsidian_required"*"_obsidian_required()"*)
              printf '0\n'
              exit 0
              ;;
            *"STARTUP_STATUS_PATH"*"tmp_path.write_text(json.dumps(payload, ensure_ascii=False))"*)
              printf '{{}}\n' > "${{STARTUP_STATUS_PATH:?}}"
              exit 0
              ;;
          esac
          printf '%s\n' "$program" | {sys.executable!s} "$@"
          exit $?
        fi
        exec {sys.executable!s} "$@"
        """,
    )


def _read_optional_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _file_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat_result = path.stat()
    except FileNotFoundError:
        return None
    return stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns


def _synthetic_startup_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    for name in ("scripts", "app", "llm_contract", "Makefile"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=(REPO_ROOT / name).is_dir())
    for path in REPO_ROOT.glob("docker-compose*"):
        if path.is_file():
            (repo / path.name).symlink_to(path)
    config = repo / "config"
    config.mkdir()
    for path in (REPO_ROOT / "config").iterdir():
        if path.name != "deploy":
            (config / path.name).symlink_to(path, target_is_directory=path.is_dir())
    pins = config / "deploy"
    pins.mkdir()
    for channel in ("dev", "test", "prod"):
        (pins / f"{channel}.env").write_text(
            f"APP_IMAGE_TAG={'0' * 40}\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n", encoding="utf-8"
        )
    return repo


def _runtime_env(
    tmp_path: Path, health: dict[str, object], *, isolated_repo: Path | None = None,
) -> dict[str, str]:
    ownership = tmp_path / "ownership"
    ownership.mkdir(mode=0o700, exist_ok=True)
    # macOS can inherit the temporary parent's group instead of the caller's.
    if ownership.stat().st_gid != os.getgid():
        os.chown(ownership, -1, os.getgid())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_docker_bin(bin_dir, health)
    _fake_curl_bin(bin_dir, health)
    _fake_inventory_python_bin(bin_dir)

    vault = tmp_path / "vault"
    (vault / "System").mkdir(parents=True)
    (vault / "Inbox").mkdir(parents=True)
    (vault / "System" / "vault.layout.md").write_text("---\n---\n", encoding="utf-8")
    (vault / "Inbox" / "note.md").write_text("hello\n", encoding="utf-8")
    if isolated_repo is None:
        isolated_repo = _synthetic_startup_repo(tmp_path)
        home = tmp_path / "home"
        home.mkdir()
        env = os.environ.copy()
        env.update(HOME=str(home), PYTHONPATH=str(isolated_repo), PYTHONDONTWRITEBYTECODE="1")
        env.pop("XDG_STATE_HOME", None)
        env.pop("XDG_CONFIG_HOME", None)
    else:
        home = tmp_path / "home"
        home.mkdir()
        env = {
            "PATH": os.environ["PATH"], "HOME": str(home),
            "PYTEST_CURRENT_TEST": "synthetic", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPATH": str(isolated_repo),
        }
    for name in (
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS",
        "INSTANCE_LEGACY_OWNER_CONFIG_PATHS",
        "RUNTIME_ENV_PATH",
        "VAULT_HOST_ROOT",
        "VAULT_ROOT_DEV",
        "VAULT_ROOT_PROD",
        "VAULT_ROOT_TEST",
        "WATCHER_RUNTIME_ENV_FILE",
        "WATCHER_VAULT_PATH",
    ):
        env.pop(name, None)
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "STARTUP_HARNESS_REPO_ROOT": str(isolated_repo),
            "VCS_REF": "0" * 40,
            # Keep the inventory boundary synthetic even if the caller or a
            # local defaults file selects a different Python interpreter.
            "PYTHON": str(bin_dir / "python3"),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
            # The fake engine is unmanaged; never load the operator's Colima profile.
            "COLIMA_RESOURCE_PROFILE_FILE": os.devnull,
            "COLIMA_RUNTIME_PROVIDER": "external",
            "COLIMA_READINESS_REQUIRED": "0",
            "DOCKER_CONTEXT": "default",
            "DOCKER_HOST": "",
            # #4519 — scope the launcher's runtime env write to this test's
            # tmp_path. export_runtime_env.sh derives its default output path
            # from its own repo location, so without this override a launcher
            # subprocess overwrites the repository's real tmp/runtime.env with
            # pytest tmp paths that later dangle and block channel deploys.
            "RUNTIME_ENV_PATH": str(tmp_path / "runtime.env"),
            "VAULT_ROOT": str(vault),
            "XDG_DATA_HOME": str(tmp_path / "xdg"),
            "DATABASE_URL": "postgresql://app:app@db:5432/app",
            "DB_DSN": "postgresql://app:app@db:5432/app",
            "LLM_PROVIDER": "mock",
            "LLM_MODEL": "mock",
            "LLM_PROVIDER_ENFORCE": "1",
            "STARTUP_CHECK_OBSIDIAN": "0",
            "STARTUP_DISK_CHECK": "0",
            "START_FLIGHT_RECORDER": "0",
            "BUILDEROPS_BOOTSTRAP": "0",
            "RESET_RUNTIME_STATE": "0",
            "HEALTH_MAX_ATTEMPTS": "1",
            "WATCHER_HEARTBEAT_TIMEOUT": "1",
            "WORKER_HEARTBEAT_TIMEOUT": "1",
            "VERIFY_RUNTIME_SERVICE_WAIT_SECONDS": "1",
            "VERIFY_RUNTIME_SERVICE_WAIT_SLEEP_SECONDS": "1",
            "STARTUP_HARNESS_PROGRESS_PATH": str(tmp_path / "startup-progress.log"),
        }
    )
    return env


def test_runtime_verify_tolerates_deferred_index_rebuild(tmp_path: Path) -> None:
    env = _runtime_env(tmp_path, _deferred_index_health())
    env["RUNTIME_VERIFY_ALLOW_DEFERRED_INDEX_REBUILD"] = "1"

    result = subprocess.run(
        ["bash", "scripts/verify_runtime_stack.sh"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "deferred index rebuild tolerated" in result.stdout
    assert "API_READY=true" in result.stdout


def test_dev_start_full_returns_zero_with_deferred_index_rebuild(tmp_path: Path) -> None:
    env = _runtime_env(tmp_path, _deferred_index_health())

    result = run_runtime_start(
        ["make", "dev-start-full"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        progress_path=Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
        total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "INFO: index rebuild is required but deferred" in result.stdout
    assert "runtime verified: true" in result.stdout


def test_dev_channel_alias_returns_zero_with_deferred_index_rebuild(tmp_path: Path) -> None:
    env = _runtime_env(tmp_path, _deferred_index_health())
    env["ENVIRONMENT"] = "dev"

    result = run_runtime_start(
        ["bash", "scripts/start_full_system.sh"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        progress_path=Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
        total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "INFO: index rebuild is required but deferred" in result.stdout
    assert "runtime verified: true" in result.stdout


@pytest.mark.parametrize(
    ("stop_failure", "phase", "reload_revision", "reconcile_failure"),
    [
        (False, "prepared", 0, False),
        (True, "prepared", 0, False),
        (False, "committed", 0, False),
        (False, "committed", 1, False),
        (False, "prepared", 0, True),
    ],
)
def test_no_vault_rebind_rejects_existing_watcher_before_acknowledgement(
    tmp_path: Path,
    stop_failure: bool,
    phase: str,
    reload_revision: int,
    reconcile_failure: bool,
) -> None:
    health = _deferred_index_health()
    health["ok"] = True
    health["required_ok"] = True
    health["checks"] = {}
    health["suggested_actions"] = []
    env = _runtime_env(tmp_path, health)
    env.pop("VAULT_ROOT", None)

    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "instance-state", "test"),
        tmp_path / "ownership",
    )
    runtime.registry.register(
        VaultRegistration(
            vault_binding_id="binding-b",
            ref=f"path:{tmp_path / 'candidate-vault'}",
            path=str(tmp_path / "candidate-vault"),
        ),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    _install_dormant_settings_rebind(
        runtime.registry,
        binding_id=None,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    prepared = SettingsRebindRecord(
        desired_revision=1,
        applied_revision=0 if phase == "prepared" else 1,
        phase=phase,
        lifecycle_posture="watcher",
        prior_binding_id=None,
        candidate_binding_id="binding-b",
        reload_revision=reload_revision,
    )
    runtime.registry.set_settings_rebind_state(
        prepared.as_payload(),
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    env["STARTUP_HARNESS_SETTINGS_REBIND_REGISTRY"] = str(runtime.registry.path)
    env["STARTUP_HARNESS_WATCHER_STOP_FAILURE"] = "1" if stop_failure else "0"
    env["STARTUP_HARNESS_REBIND_RECONCILE_FAILURE"] = "1" if reconcile_failure else "0"

    result = run_runtime_start(
        ["bash", "scripts/start_full_system.sh"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        progress_path=Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
        total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
    )

    if phase == "committed" and reload_revision == 0:
        assert result.returncode != 0
        assert "cannot stop the watcher while a committed settings rebind is pending" in result.stderr
        assert runtime.open_settings_rebind_store().read() == prepared
        progress = Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).read_text(encoding="utf-8")
        assert "--check-only" in progress
        assert " stop watcher" not in progress
        assert "settings-rebind-no-lifecycle --registry-path" not in progress
        return

    if phase == "committed":
        assert result.returncode == 0, result.stderr + result.stdout
        record = runtime.open_settings_rebind_store().read()
        assert record.phase == "no_lifecycle"
        assert record.reload_revision == 1
        progress = Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).read_text(encoding="utf-8")
        progress_lines = progress.splitlines()
        watcher_stop_index = next(
            index for index, line in enumerate(progress_lines) if " stop watcher" in line
        )
        acknowledgement_index = next(
            index
            for index, line in enumerate(progress_lines)
            if "settings-rebind-no-lifecycle --registry-path" in line
        )
        assert watcher_stop_index < acknowledgement_index
        return

    if stop_failure:
        assert result.returncode != 0
        assert "could not stop the existing watcher" in result.stderr
        assert runtime.open_settings_rebind_store().read() == prepared
        progress = Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).read_text(encoding="utf-8")
        assert "settings-rebind-no-lifecycle --registry-path" not in progress
        return

    if reconcile_failure:
        assert result.returncode != 0
        assert "could not reconcile durable settings rebind lifecycle" in result.stderr
        assert runtime.open_settings_rebind_store().read() == prepared
        progress_lines = Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).read_text(
            encoding="utf-8"
        ).splitlines()
        watcher_stop_index = next(
            index for index, line in enumerate(progress_lines) if " stop watcher" in line
        )
        watcher_restart_index = next(
            index
            for index, line in enumerate(progress_lines)
            if " start watcher" in line
        )
        assert watcher_stop_index < watcher_restart_index
        return

    assert result.returncode == 0, result.stderr + result.stdout
    record = runtime.open_settings_rebind_store().read()
    assert record.phase == "no_lifecycle"
    assert record.lifecycle_posture == "no_lifecycle"
    assert record.desired_revision == record.applied_revision == 1
    progress = Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).read_text(encoding="utf-8")
    assert "settings-rebind-no-lifecycle" in progress
    progress_lines = progress.splitlines()
    watcher_stop_index = next(
        index for index, line in enumerate(progress_lines) if " stop watcher" in line
    )
    acknowledgement_index = next(
        index
        for index, line in enumerate(progress_lines)
        if "settings-rebind-no-lifecycle --registry-path" in line
    )
    assert watcher_stop_index < acknowledgement_index


def test_prod_start_full_rejects_deferred_index_rebuild(tmp_path: Path, monkeypatch) -> None:
    checkout_evidence = [REPO_ROOT / "tmp" / name for name in ("startup_status.json", "latest_watcher_tick_log")]
    before = [_file_identity(path) for path in checkout_evidence]
    inherited_ownership = tmp_path / "inherited-ownership"
    inherited_ownership.mkdir()
    sentinel = inherited_ownership / "sentinel"
    sentinel.write_text("untouched", encoding="utf-8")
    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(inherited_ownership))
    env = _runtime_env(tmp_path, _deferred_index_health())
    env["COMPOSE_FILE"] = "docker-compose.yaml:docker-compose.prod.yml"
    env["COMPOSE_PROJECT_NAME"] = "pkm-prod"
    env["PKM_ENVIRONMENT"] = "prod"
    archive_marker = configure_ready_archive_gate(env, tmp_path, delegate_python=env["PYTHON"])

    result = run_runtime_start(
        ["bash", "scripts/start_full_system.sh"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        progress_path=Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
        total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
    )

    assert result.returncode == 1
    assert "required health ok=true not met" in result.stdout
    assert "runtime verified: true" not in result.stdout
    assert_archive_gate_preceded_host_mutation(
        archive_marker,
        Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
    )
    assert list(inherited_ownership.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert (tmp_path / "ownership" / "settings-rebind-runtime-floor-prod.json").is_file()
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    assert all((repo / "tmp" / path.name).is_file() for path in checkout_evidence)
    assert [_file_identity(path) for path in checkout_evidence] == before


def test_runtime_verify_rejects_hard_health_failures(tmp_path: Path) -> None:
    env = _runtime_env(tmp_path, _hard_failure_health())
    env["RUNTIME_VERIFY_ALLOW_DEFERRED_INDEX_REBUILD"] = "1"

    result = subprocess.run(
        ["bash", "scripts/verify_runtime_stack.sh"],
        cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "required health ok=true not met" in result.stdout
    assert "API_READY=false" in result.stdout


@pytest.mark.parametrize(
    ("channel", "initial_inbox", "initial_system", "scope", "layout_failure"),
    [
        ("dev", "Inbox", "System", "", False),
        ("test", "Old Inbox", "Old System", "custom/**/*.md", False),
        ("dev", "Old Inbox", "Old System", "custom/**/*.md", True),
    ],
    ids=["same-layout", "resolved-layout", "layout-unavailable"],
)
def test_startup_runtime_env_has_unique_layout_keys(
    tmp_path: Path,
    channel: str,
    initial_inbox: str,
    initial_system: str,
    scope: str,
    layout_failure: bool,
) -> None:
    env = _writer_env(tmp_path / "layout-case")
    env.update(
        PKM_ENVIRONMENT=channel,
        COMPOSE_PROJECT_NAME=f"pkm-{channel}",
        SIGNBOARD_ROOT=str(tmp_path / "signboard"),
        VAULT_INBOX_DIR_REL=initial_inbox,
        VAULT_SYSTEM_DIR_REL=initial_system,
        WATCHER_SCOPE_GLOB=scope,
        STARTUP_HARNESS_LAYOUT_FAILURE=str(int(layout_failure)),
    )
    progress = Path(env["STARTUP_HARNESS_PROGRESS_PATH"])
    try:
        result = run_runtime_start(
            ["bash", "scripts/start_full_system.sh"],
            cwd=Path(env["STARTUP_HARNESS_REPO_ROOT"]),
            env=env,
            progress_path=progress,
            total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
        )
    except (RuntimeStartHarnessTimeout, OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("synthetic startup timed out") from None
    status = result.returncode
    assert status == 0, "startup failed"
    _assert_runtime_match("vault-layout-ensure" in progress.read_text(encoding="utf-8"), "layout attempted")

    # Check keys before a mapping can hide duplicates. Keep values out of failure output.
    lines = Path(env["RUNTIME_ENV_PATH"]).read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert len(keys) == len(set(keys))
    values = dict(line.split("=", 1) for line in lines if "=" in line)
    _assert_runtime_match(values["VAULT_INBOX_DIR_REL"] == (initial_inbox if layout_failure else "Inbox"), "inbox")
    _assert_runtime_match(values["VAULT_SYSTEM_DIR_REL"] == (initial_system if layout_failure else "System"), "system")
    _assert_runtime_match(values["WATCHER_SCOPE_GLOB"] == (scope or "Inbox/*.md,Inbox/**/*.md"), "scope")
    _assert_runtime_match(values["LLM_MODEL"] == "mock", "model")
    _assert_runtime_match(bool(values["WATCHER_TICK_LOG_PATH"]), "tick path present")


def _assert_runtime_match(matches: bool, field: str) -> None:
    # Keep generated values out of pytest's assertion introspection and CI logs.
    assert matches, f"runtime {field} mismatch"


def test_startup_refuses_multiline_resolved_layout(tmp_path: Path) -> None:
    env = _writer_env(tmp_path / "startup")
    snapshot = tmp_path / "before-layout.env"
    env["STARTUP_HARNESS_LAYOUT_SNAPSHOT"] = str(snapshot)
    env["STARTUP_HARNESS_LAYOUT_JSON"] = json.dumps({
        "inbox_folder": "private-canary\nUNEXPECTED_FIELD=1", "system_folder": "System",
    })
    process = _start_writer(env)
    status = _wait_writer(process)
    assert status != 0, "multiline layout was accepted"
    assert snapshot.exists(), "layout path not reached"
    _assert_runtime_match(Path(env["RUNTIME_ENV_PATH"]).read_bytes() == snapshot.read_bytes(),
                          "rejected layout preserves snapshot")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime layout refused: invalid value" in log, "layout refusal")
    _assert_runtime_match("private-canary" not in log, "no value in log")


@pytest.mark.parametrize("key", ["DISPATCHER_HOST_STATE_DIR", "VAULT_ROOT", "SIGNBOARD_ROOT"])
def test_startup_refuses_raw_multiline_inputs_before_writing(tmp_path: Path, key: str) -> None:
    env = _writer_env(tmp_path / "startup")
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env[key] = "private-canary\n"
    status = _wait_writer(_start_writer(env))
    assert status == 78, "expected input refusal"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    _assert_runtime_match(not Path(str(target) + ".writer.lock").exists(), "no writer claim")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime env input refused" in log, "input refusal")
    _assert_runtime_match("private-canary" not in log, "no value in log")


@pytest.mark.parametrize("source", ["system-settings", "layout-note"])
def test_startup_refuses_multiline_inferred_layout(tmp_path: Path, source: str) -> None:
    env = _writer_env(tmp_path / "startup")
    env.pop("VAULT_INBOX_DIR_REL", None)
    vault = Path(env["VAULT_ROOT"])
    if source == "system-settings":
        settings = vault / "settings"
        settings.mkdir()
        (settings / "system-settings.md").write_text(
            '---\npaths:\n  inbox_dir_rel: "private-canary\\nUNEXPECTED_FIELD=1"\n---\n',
            encoding="utf-8",
        )
    else:
        (vault / "System/vault.layout.md").write_text(
            '---\ninbox_folder: |\n  private-canary\n---\n', encoding="utf-8",
        )
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    status = _wait_writer(_start_writer(env))
    assert status != 0, "multiline inferred layout was accepted"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime layout refused: multiline value" in log, "layout refusal")
    _assert_runtime_match("private-canary" not in log, "no value in log")


@pytest.mark.parametrize("source", ["explicit-note", "explicit-directory", "note-over-env", "layout-block", "unreadable"])
def test_startup_refuses_selected_layout_source(tmp_path: Path, source: str) -> None:
    env = _writer_env(tmp_path / "startup")
    vault = Path(env["VAULT_ROOT"])
    note = vault / "System/vault.layout.md"
    if source in {"explicit-note", "explicit-directory"}:
        note = vault / "Other/vault.layout.md"
        note.parent.mkdir()
        env["VAULT_LAYOUT_NOTE_REL"] = "Other/vault.layout.md"
        if source == "explicit-directory":
            note.mkdir()
    elif source == "layout-block":
        note.unlink()
        env.pop("VAULT_INBOX_DIR_REL", None)
        settings = vault / "settings"
        settings.mkdir()
        (settings / "system-settings.md").write_text(
            '---\nlayout:\n  inbox_folder: "private-canary\\nUNEXPECTED_FIELD=1"\n---\n',
            encoding="utf-8",
        )
    if source == "explicit-directory":
        pass
    elif source == "unreadable":
        note.write_bytes(b"---\n\xff\n---\n")
    elif source != "layout-block":
        note.write_text('---\ninbox_folder: "private-canary\\nUNEXPECTED_FIELD=1"\n---\n', encoding="utf-8")
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    status = _wait_writer(_start_writer(env))
    assert status != 0, "invalid selected layout source was accepted"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime layout" in log, "layout refusal")
    _assert_runtime_match("private-canary" not in log, "no value in log")


def test_startup_refuses_selected_note_when_other_has_null_folder(tmp_path: Path) -> None:
    env = _writer_env(tmp_path / "startup")
    vault = Path(env["VAULT_ROOT"])
    (vault / "System/vault.layout.md").write_text(
        '---\nsystem_folder: null\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n', encoding="utf-8",
    )
    other = vault / "Other/vault.layout.md"
    other.parent.mkdir()
    other.write_text(
        '---\nsystem_folder: Other\ninbox_folder: "private-canary\\nUNEXPECTED_FIELD=1"\ndesk_folder: Desk\n---\n',
        encoding="utf-8",
    )
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    status = _wait_writer(_start_writer(env))
    assert status != 0, "invalid selected layout was accepted"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime layout" in log, "layout refusal")
    _assert_runtime_match("private-canary" not in log, "no value in log")


@pytest.mark.parametrize("source", ["multiline", "unreadable"])
@pytest.mark.parametrize("selection", ["explicit", "preferred", "discovered", "preferred_without_inbox"])
def test_layout_inference_ignores_unused_system_settings(tmp_path: Path, source: str, selection: str) -> None:
    vault = tmp_path / "vault"
    note = vault / "System/vault.layout.md"
    note.parent.mkdir(parents=True)
    note.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n')
    settings = vault / "settings/system-settings.md"
    settings.parent.mkdir()
    if source == "unreadable":
        settings.mkdir()
    else:
        settings.write_text('---\npaths:\n  system_dir_rel: "private-canary\\nUNEXPECTED_FIELD=1"\n---\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_ROOT": str(vault),
           "LLM_PROVIDER": "mock", "PYTHONPATH": str(REPO_ROOT), "VAULT_SYSTEM_DIR_REL": "System",
           "VAULT_INBOX_DIR_REL": "Inbox"}
    if selection == "explicit":
        env["VAULT_LAYOUT_NOTE_REL"] = "System/vault.layout.md"
    elif selection == "discovered":
        env["VAULT_SYSTEM_DIR_REL"] = "Missing"
    elif selection == "preferred_without_inbox" and source == "unreadable":
        env.pop("VAULT_INBOX_DIR_REL")
    elif selection == "preferred_without_inbox":
        # A readable settings file can supply the missing inbox path, but its
        # overridden system path must not be validated.
        env.pop("VAULT_INBOX_DIR_REL")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/start_full_system_env.sh; infer_start_full_system_vault_layout_env "$VAULT_ROOT"'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, "unused settings blocked layout inference"
    assert "VAULT_DESK_DIR_REL=Desk" in result.stdout.splitlines(), "selected layout changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_layout_discovery_ignores_overridden_note_fields(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    selected = vault / "System/Nested/vault.layout.md"
    selected.parent.mkdir(parents=True)
    selected.write_text('---\nsystem_folder: System/Nested\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n')
    other = vault / "Other/vault.layout.md"
    other.parent.mkdir()
    other.write_text('---\nsystem_folder: "private-canary\\nUNEXPECTED_FIELD=1"\ndesk_folder: Desk\n---\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_ROOT": str(vault),
           "LLM_PROVIDER": "mock", "PYTHONPATH": str(REPO_ROOT), "VAULT_SYSTEM_DIR_REL": "System/Nested",
           "VAULT_INBOX_DIR_REL": "Inbox", "VAULT_LAYOUT_NOTE_REL": "System/Nested/vault.layout.md"}
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/start_full_system_env.sh; infer_start_full_system_vault_layout_env "$VAULT_ROOT"'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, "overridden layout field blocked inference"
    assert "VAULT_DESK_DIR_REL=Desk" in result.stdout.splitlines()
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_layout_inference_ignores_overridden_layout_defaults(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    settings = vault / "settings/system-settings.md"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        '---\nlayout:\n  system_folder: "private-canary\\nUNEXPECTED_FIELD=1"\n'
        '  inbox_folder: Inbox\n  desk_folder: Desk\n---\n'
    )
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_ROOT": str(vault),
           "LLM_PROVIDER": "mock", "PYTHONPATH": str(REPO_ROOT), "VAULT_SYSTEM_DIR_REL": "System",
           "VAULT_INBOX_DIR_REL": "Inbox"}
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/start_full_system_env.sh; infer_start_full_system_vault_layout_env "$VAULT_ROOT"'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, "overridden layout default blocked inference"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("case", ["preferred-directory", "minimal-anchor", "minimal-ambiguous", "tagged-value",
                                  "unused-malformed", "explicit-nested", "settings-directory", "yaml-separator",
                                  "minimal-cr", "textual-zero"])
def test_layout_inference_uses_selected_safe_fields(tmp_path: Path, case: str) -> None:
    vault = tmp_path / "vault"
    note = vault / "System/vault.layout.md"
    note.parent.mkdir(parents=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_ROOT": str(vault),
           "LLM_PROVIDER": "mock", "PYTHONPATH": str(REPO_ROOT)}
    if case == "preferred-directory":
        note.mkdir()
        env["VAULT_SYSTEM_DIR_REL"] = "System"
    elif case in {"minimal-anchor", "minimal-ambiguous", "minimal-cr"}:
        if case == "minimal-cr":
            note.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\rdesk_folder: Injected\n---\n')
        else:
            note.write_text('---\nsystem_folder: System\ninbox_folder: &inbox |\n  private-canary\ndesk_folder: Desk\n---\n')
        if case == "minimal-ambiguous":
            other = vault / "Other/vault.layout.md"
            other.parent.mkdir()
            other.write_text('---\nsystem_folder: Other\n---\n')
        binary = tmp_path / "bin"
        binary.mkdir()
        python = binary / "python"
        python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" -S "$@"\n')
        python.chmod(0o755)
        env.update(PATH=f"{binary}:{env['PATH']}", REAL_PYTHON=sys.executable)
    elif case == "tagged-value":
        note.write_text('---\nsystem_folder: System\ninbox_folder: !!int "private-canary\\nEXTRA=1"\ndesk_folder: Desk\n---\n')
    elif case == "explicit-nested":
        nested = vault / "System/Nested/vault.layout.md"
        nested.parent.mkdir()
        nested.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n')
        archive = vault / "Archive/vault.layout.md"
        archive.parent.mkdir()
        archive.write_bytes(b"---\n\xff\n---\n")
        env.update(VAULT_LAYOUT_NOTE_REL="System/Nested/vault.layout.md", VAULT_SYSTEM_DIR_REL="System",
                   VAULT_INBOX_DIR_REL="Inbox", VAULT_DESK_DIR_REL="Desk")
    elif case == "settings-directory":
        (vault / "settings/system-settings.md").mkdir(parents=True)
        note.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n')
        env["VAULT_SYSTEM_DIR_REL"] = "System"
    elif case == "yaml-separator":
        note.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\x85desk_folder: Desk\n---\n')
    elif case == "textual-zero":
        note.write_text('---\nsystem_folder: System\ninbox_folder: 00\ndesk_folder: Desk\n---\n')
    else:
        note.write_text('---\nsystem_folder: System\ninbox_folder: Inbox\ndesk_folder: Desk\n---\n')
        bad = vault / "Bad/vault.layout.md"
        bad.parent.mkdir()
        bad.write_text('---\nsystem_folder: Bad\ninbox_folder: Bad\ndesk_folder: Bad\nignore_glob: [\n---\n')
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/start_full_system_env.sh; infer_start_full_system_vault_layout_env "$VAULT_ROOT"'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    if case in {"unused-malformed", "explicit-nested", "textual-zero", "settings-directory", "yaml-separator", "minimal-ambiguous"}:
        assert result.returncode == 0, "unused malformed candidate blocked selection"
        if case == "textual-zero":
            assert "VAULT_INBOX_DIR_REL=00" in result.stdout.splitlines(), "folder spelling changed"
        if case == "yaml-separator":
            assert "VAULT_INBOX_DIR_REL=Inbox" in result.stdout.splitlines()
            assert "VAULT_DESK_DIR_REL=Desk" in result.stdout.splitlines()
    else:
        assert result.returncode != 0, "invalid selected layout was accepted"
        assert "ERROR: runtime layout" in result.stderr, "expected redacted refusal"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def _writer_env(root: Path, scope: str = "") -> dict[str, str]:
    root.mkdir()
    repo = root / "repo"
    repo.mkdir()
    (repo / "sitecustomize.py").write_text("", encoding="utf-8")
    for path in [REPO_ROOT / name for name in ("scripts", "config", "app", "llm_contract")]:
        (repo / path.name).symlink_to(path, target_is_directory=True)
    for path in REPO_ROOT.glob("docker-compose*"):
        if path.is_file():
            (repo / path.name).symlink_to(path)
    health = _deferred_index_health()
    health.update(ok=True, required_ok=True, checks={}, suggested_actions=[])
    env = _runtime_env(root, health, isolated_repo=repo)
    env.update(
        STARTUP_HARNESS_REPO_ROOT=str(repo),
        PKM_ENVIRONMENT="dev",
        COMPOSE_PROJECT_NAME="pkm-dev",
        INSTANCE_OWNERSHIP_HOST_STATE_DIR=str(root / "ownership"),
        SIGNBOARD_ROOT=str(root / "signboard"),
        VAULT_INBOX_DIR_REL="Old Inbox",
        VAULT_SYSTEM_DIR_REL="Old System",
        WATCHER_SCOPE_GLOB=scope,
    )
    return env


@pytest.mark.parametrize("invalid", ["[", "!!bool invalid"])
def test_layout_inference_preserves_selected_folders_on_unrelated_yaml_error(tmp_path: Path, invalid: str) -> None:
    vault = tmp_path / "vault"
    note = vault / "System/vault.layout.md"
    note.parent.mkdir(parents=True)
    note.write_text(f"---\nsystem_folder: System\ninbox_folder: Mail\ndesk_folder: Desk\nignore_glob: {invalid}\n---\n")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_ROOT": str(vault),
           "LLM_PROVIDER": "mock", "PYTHONPATH": str(REPO_ROOT)}
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/start_full_system_env.sh; infer_start_full_system_vault_layout_env "$VAULT_ROOT"'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, "unrelated YAML error blocked layout"
    assert "VAULT_INBOX_DIR_REL=Mail" in result.stdout.splitlines()


def _wait_for_layout(process: subprocess.Popen[bytes] | None, gate: Path) -> None:
    if process is None:
        raise RuntimeError("could not start synthetic writer")
    deadline = time.monotonic() + 120
    while not Path(str(gate) + ".ready").exists():
        assert process.poll() is None, "startup exited before layout rendezvous"
        assert time.monotonic() < deadline, "layout rendezvous timed out"
        time.sleep(0.02)


def _finish_gated_writer(process: subprocess.Popen[bytes] | None, gate: Path) -> None:
    Path(str(gate) + ".release").touch()
    _wait_writer(process)


def _wait_writer(process: subprocess.Popen[bytes] | None) -> int:
    if process is None:
        return -1
    try:
        return process.wait(timeout=120)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise


def _start_writer(env: dict[str, str]) -> subprocess.Popen[bytes] | None:
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    try:
        with (Path(env["HOME"]).parent / "startup.log").open("wb") as log:
            return subprocess.Popen(
                ["bash", "scripts/start_full_system.sh"], cwd=repo, env=env,
                stdout=log, stderr=log, start_new_session=True,
            )
    except (OSError, ValueError, subprocess.SubprocessError):
        # Do not let subprocess tracebacks render the synthetic environment.
        return None


def _read_writer_state(path: Path) -> dict[str, str] | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(state, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in state.items()):
        return None
    return state


def _synthetic_command_status(args: list[str], env: dict[str, str], cwd: Path | None = None) -> int:
    try:
        return subprocess.run(
            args, env=env, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
        ).returncode
    except (OSError, ValueError, subprocess.SubprocessError):
        # Return a status instead of exposing subprocess arguments or environment.
        return -1


@pytest.mark.parametrize("first_scope", ["", "explicit/**/*.md"], ids=["derived", "explicit"])
def test_concurrent_startup_runtime_env_keeps_unique_watcher_keys(
    tmp_path: Path, first_scope: str,
) -> None:
    first = _writer_env(tmp_path / "first", first_scope)
    second = _writer_env(tmp_path / "second", "other/**/*.md" if not first_scope else "")
    second["RUNTIME_ENV_PATH"] = first["RUNTIME_ENV_PATH"]
    gate = tmp_path / "layout"
    first["STARTUP_HARNESS_LAYOUT_GATE"] = str(gate)
    writer = _start_writer(first)
    try:
        _wait_for_layout(writer, gate)
        contender = _start_writer(second)
        contender_status = _wait_writer(contender)
        assert contender_status == 0
        winner = Path(first["RUNTIME_ENV_PATH"]).read_bytes()
    finally:
        _finish_gated_writer(writer, gate)
    assert writer.returncode == 75
    _assert_runtime_match(Path(first["RUNTIME_ENV_PATH"]).read_bytes() == winner, "winner file")
    lines = Path(first["RUNTIME_ENV_PATH"]).read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert len(keys) == len(set(keys))
    values = dict(line.split("=", 1) for line in lines if "=" in line)
    assert keys.count("WATCHER_TICK_LOG_PATH") == keys.count("WATCHER_SCOPE_GLOB") == 1
    _assert_runtime_match(
        values["WATCHER_SCOPE_GLOB"] == (second["WATCHER_SCOPE_GLOB"] or "Inbox/*.md,Inbox/**/*.md"), "scope",
    )
    _assert_runtime_match(values["VAULT_INBOX_DIR_REL"] == "Inbox", "inbox")


def test_runtime_env_writer_isolation_and_recovery(tmp_path: Path) -> None:
    first = _writer_env(tmp_path / "first")
    second = _writer_env(tmp_path / "second", "separate/**/*.md")
    gate = tmp_path / "layout"
    first["STARTUP_HARNESS_LAYOUT_GATE"] = str(gate)
    writer = _start_writer(first)
    try:
        _wait_for_layout(writer, gate)
        status = _wait_writer(_start_writer(second))
        assert status == 0
        assert writer.poll() is None
        assert not Path(str(gate) + ".timeout").exists()
    finally:
        _finish_gated_writer(writer, gate)
    assert writer.returncode == 0

    # Fail the real launcher at its export boundary after it acquires the writer lock.
    bash = Path(second["PATH"].split(os.pathsep)[0]) / "bash"
    _write_executable(bash, '''
        #!/bin/bash
        if [ "${1:-}" = scripts/export_runtime_env.sh ]; then
          exit 42
        fi
        exec /bin/bash "$@"
    ''')
    status = _wait_writer(_start_writer(second))
    assert status == 42
    lock = Path(second["RUNTIME_ENV_PATH"] + ".writer.lock")
    _assert_runtime_match(_read_writer_state(lock) == {}, "released lock")
    bash.unlink()
    status = _wait_writer(_start_writer(second))
    assert status == 0

    # An interrupted launcher leaves a reclaimable claim, even while its
    # external child is still alive. A delayed write from that claim is fenced.
    interrupted_gate = tmp_path / "interrupted"
    first["STARTUP_HARNESS_LAYOUT_GATE"] = str(interrupted_gate)
    interrupted = _start_writer(first)
    try:
        _wait_for_layout(interrupted, interrupted_gate)
        target = Path(first["RUNTIME_ENV_PATH"])
        claim = _read_writer_state(Path(str(target) + ".writer.lock"))
        if claim is None or "token" not in claim:
            raise RuntimeError("invalid synthetic writer state")
        interrupted.kill()
        interrupted.wait(timeout=10)
        first.pop("STARTUP_HARNESS_LAYOUT_GATE")
        status = _wait_writer(_start_writer(first))
        assert status == 0
        before = target.read_bytes()
        status = _synthetic_command_status(
            ["python3", "scripts/lib/runtime_env_writer.py", "upsert", str(target),
             "WATCHER_SCOPE_GLOB", "stale/**/*.md"],
            {**first, "PKM_RUNTIME_ENV_WRITER_TOKEN": claim["token"]},
            cwd=Path(first["STARTUP_HARNESS_REPO_ROOT"]),
        )
        assert status == 75
        _assert_runtime_match(target.read_bytes() == before, "recovered file")
    finally:
        Path(str(interrupted_gate) + ".release").touch()
        if interrupted is not None:
            if interrupted.poll() is None:
                interrupted.kill()
                interrupted.wait(timeout=10)
            try:
                os.killpg(interrupted.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    for env, scope in ((first, "Inbox/*.md,Inbox/**/*.md"), (second, "separate/**/*.md")):
        lines = Path(env["RUNTIME_ENV_PATH"]).read_text(encoding="utf-8").splitlines()
        keys = [line.partition("=")[0] for line in lines if "=" in line]
        assert len(keys) == len(set(keys))
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        _assert_runtime_match(values["WATCHER_SCOPE_GLOB"] == scope, "isolated scope")
    _assert_writer_fencing(tmp_path)


def _assert_writer_fencing(root: Path) -> None:
    target = root / "fencing.env"
    candidate = root / "candidate.env"
    helper = REPO_ROOT / "scripts/lib/runtime_env_writer.py"
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "PYTEST_CURRENT_TEST": "synthetic"}
    old_token, new_token = "a" * 32, "b" * 32

    def invoke(operation: str, *args: str, token: str = "") -> int:
        child_env = dict(env)
        if token:
            child_env["PKM_RUNTIME_ENV_WRITER_TOKEN"] = token
        return _synthetic_command_status(
            [sys.executable, str(helper), operation, str(target), *args], child_env,
        )

    candidate.write_text("KEY=original\n", encoding="utf-8")
    status = invoke("claim", token=old_token)
    assert status == 0
    status = invoke("publish", str(candidate), token=old_token)
    assert status == 0
    candidate.write_text("KEY=replacement\n", encoding="utf-8")
    status = invoke("claim", token=new_token)
    assert status == 0
    status = invoke("publish", str(candidate), token=new_token)
    assert status == 0
    candidate.write_text("KEY=standalone\n", encoding="utf-8")
    status = invoke("upsert", "KEY", "stale", token=old_token)
    assert status == 75
    status = invoke("release", token=old_token)
    assert status == 75
    _assert_runtime_match(target.read_text(encoding="utf-8") == "KEY=replacement\n", "replacement file")

    # Failure after fencing but before replacement leaves the complete file
    # intact, and neither the old writer nor a later retry can append stale data.
    status = invoke("claim", token=old_token)
    assert status == 0
    status = invoke("publish", str(root / "missing.env"), token=old_token)
    assert status == 1
    _assert_runtime_match(target.read_text(encoding="utf-8") == "KEY=replacement\n", "failed publication")
    status = invoke("upsert", "KEY", "stale", token=new_token)
    assert status == 75
    candidate.write_text("KEY=replacement\n", encoding="utf-8")
    status = invoke("claim", token=new_token)
    assert status == 0
    status = invoke("publish", str(candidate), token=new_token)
    assert status == 0
    candidate.write_text("KEY=standalone\n", encoding="utf-8")

    lock = Path(str(target) + ".writer.lock")
    previous_lock = lock.read_bytes()
    status = _synthetic_command_status(
        [sys.executable, str(helper), "publish", str(lock), str(candidate)],
        env,
    )
    assert status == 1
    _assert_runtime_match(lock.read_bytes() == previous_lock, "protected lock")
    assert candidate.exists()

    # A failed ownership update must not publish the standalone candidate.
    from scripts.lib import runtime_env_writer as writer

    with patch.dict(os.environ, {"PKM_RUNTIME_ENV_WRITER_TOKEN": ""}), patch.object(
        writer, "_save_state", side_effect=OSError("synthetic state failure")
    ):
        with pytest.raises(OSError):
            writer.publish(target, candidate)
    _assert_runtime_match(target.read_text(encoding="utf-8") == "KEY=replacement\n", "failed state update")
    assert candidate.exists()

    # A standalone publication also fences the previous startup generation.
    status = invoke("publish", str(candidate))
    assert status == 0
    status = invoke("upsert", "KEY", "stale", token=new_token)
    assert status == 75
    _assert_runtime_match(target.read_text(encoding="utf-8") == "KEY=standalone\n", "standalone file")

    target = root / "linked.env"
    lock = Path(str(target) + ".writer.lock")
    protected = root / "protected"
    protected.write_text("untouched", encoding="utf-8")
    os.link(protected, lock)
    candidate.write_text("KEY=linked\n", encoding="utf-8")
    status = invoke("publish", str(candidate), token=new_token)
    assert status == 1
    _assert_runtime_match(protected.read_text(encoding="utf-8") == "untouched", "protected file")


def test_launcher_tests_do_not_write_repo_runtime_env(tmp_path: Path) -> None:
    """A launcher writes the scoped runtime env and leaves repo defaults alone."""
    env = _runtime_env(tmp_path, _deferred_index_health())
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    repo_runtime_env = repo / "tmp" / "runtime.env"
    repo_test_runtime_env = repo / "tmp-test" / "runtime.env"
    for path in (repo_runtime_env, repo_test_runtime_env):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SYNTHETIC=unchanged\n", encoding="utf-8")
    before = _read_optional_bytes(repo_runtime_env)
    before_test = _read_optional_bytes(repo_test_runtime_env)

    env["COMPOSE_FILE"] = "docker-compose.yaml:docker-compose.prod.yml"
    env["COMPOSE_PROJECT_NAME"] = "pkm-prod"
    env["PKM_ENVIRONMENT"] = "prod"
    archive_marker = configure_ready_archive_gate(env, tmp_path, delegate_python=env["PYTHON"])

    result = run_runtime_start(
        ["bash", "scripts/start_full_system.sh"],
        cwd=repo,
        env=env,
        progress_path=Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
        total_timeout=STARTUP_FIXTURE_TIMEOUT_SECONDS,
    )

    # Same launcher conclusion as the deferred-index prod rejection scenario;
    # a launcher that failed before exporting the runtime env would make the
    # invariance below vacuous, so prove the scoped write actually happened.
    assert result.returncode == 1, result.stderr + result.stdout
    scoped_runtime_env = tmp_path / "runtime.env"
    assert scoped_runtime_env.exists(), result.stderr + result.stdout
    scoped_content = scoped_runtime_env.read_text(encoding="utf-8")
    assert f"VAULT_HOST_ROOT={tmp_path / 'vault'}" in scoped_content
    assert_archive_gate_preceded_host_mutation(
        archive_marker,
        Path(env["STARTUP_HARNESS_PROGRESS_PATH"]),
    )

    # The repository's own operator state stayed byte-identical.
    assert _read_optional_bytes(repo_runtime_env) == before
    assert _read_optional_bytes(repo_test_runtime_env) == before_test


def test_unscoped_runtime_env_write_is_refused_under_pytest(tmp_path: Path) -> None:
    """#4519 guard: without RUNTIME_ENV_PATH, a pytest-driven export fails loud.

    A future launcher test that forgets to scope its runtime env must be
    refused before any write to the repository's real ``tmp/runtime.env`` —
    not silently redirected.
    """
    env = _runtime_env(tmp_path, _deferred_index_health())
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    repo_runtime_env = repo / "tmp" / "runtime.env"
    repo_test_runtime_env = repo / "tmp-test" / "runtime.env"
    before = _read_optional_bytes(repo_runtime_env)
    before_test = _read_optional_bytes(repo_test_runtime_env)

    env.pop("RUNTIME_ENV_PATH", None)
    env.pop("COMPOSE_PROJECT_NAME", None)
    # The guard keys on the marker pytest itself exports to subprocesses; the
    # harness env must still carry it for the guard to be reachable at all.
    assert "PYTEST_CURRENT_TEST" in env

    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 3, result.stderr + result.stdout
    assert "refusing to write" in result.stderr
    assert "RUNTIME_ENV_PATH" in result.stderr
    assert _read_optional_bytes(repo_runtime_env) == before
    assert _read_optional_bytes(repo_test_runtime_env) == before_test


def test_operator_invocation_still_writes_repo_runtime_env(tmp_path: Path) -> None:
    """#4519 non-regression: a real operator invocation writes the repo default.

    The exporter is copied into a tmp_path-scoped fake repo root so the
    repo-relative default (``<root>/tmp/runtime.env``, derived from the
    script's own location) can be exercised end-to-end without touching this
    repository's real file. The pytest markers are removed from the child
    environment exactly as an operator shell would lack them.
    """
    fake_root = tmp_path / "fake-repo"
    (fake_root / "scripts" / "lib").mkdir(parents=True)
    for rel in (
        "scripts/export_runtime_env.sh", "scripts/lib/load_env_defaults.sh",
        "scripts/lib/runtime_env_writer.py",
    ):
        (fake_root / rel).write_bytes((REPO_ROOT / rel).read_bytes())

    # The exporter's inline Python needs the interpreter that carries the app
    # dependencies; expose it as `python3` the way an operator PATH would.
    bin_dir = tmp_path / "operator-bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "python3",
        f"""
        #!/usr/bin/env bash
        exec {sys.executable!s} "$@"
        """,
    )

    vault = tmp_path / "operator-vault"
    vault.mkdir()

    env = os.environ.copy()
    for name in (
        "COMPOSE_PROJECT_NAME",
        "NO_VAULT_MODE",
        "PYTEST_CURRENT_TEST",
        "PYTEST_VERSION",
        "RUNTIME_ENV_PATH",
        "VAULT_HOST_ROOT",
        "WATCHER_RUNTIME_ENV_FILE",
    ):
        env.pop(name, None)
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "PYTHONPATH": str(REPO_ROOT),
            "VAULT_ROOT": str(vault),
            "DATABASE_URL": "postgresql://app:app@db:5432/app",
            "DB_DSN": "postgresql://app:app@db:5432/app",
            "LLM_PROVIDER": "mock",
        }
    )

    result = subprocess.run(
        ["bash", str(fake_root / "scripts" / "export_runtime_env.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    written = fake_root / "tmp" / "runtime.env"
    assert written.exists(), result.stderr + result.stdout
    content = written.read_text(encoding="utf-8")
    assert f"VAULT_HOST_ROOT={vault}" in content
    assert "VAULT_ROOT=/app/vault" in content


def test_startup_ignores_unused_multiline_ollama_model_default(tmp_path: Path) -> None:
    env = _writer_env(tmp_path / "startup")
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    (repo / ".env").write_text("OLLAMA_MODEL='unused\nUNEXPECTED_FIELD=1'\n", encoding="utf-8")
    env["LLM_PROVIDER"] = "mock"
    status = _wait_writer(_start_writer(env))
    assert status == 0, "unused default blocked startup"
    lines = Path(env["RUNTIME_ENV_PATH"]).read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert len(keys) == len(set(keys))
    _assert_runtime_match("LLM_PROVIDER=mock" in lines, "provider")
    assert "OLLAMA_MODEL" not in keys and "UNEXPECTED_FIELD" not in keys


_LAYOUT_INPUTS = (
    "VAULT_LAYOUT_NOTE_REL", "VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL",
    "VAULT_DESK_DIR_REL", "WATCHER_SCOPE_GLOB",
)


def _prepare_idle_writer(tmp_path: Path) -> dict[str, str]:
    env = _writer_env(tmp_path / "startup")
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "instance-state", "test"),
        tmp_path / "startup" / "ownership",
    )
    _install_dormant_settings_rebind(runtime.registry, binding_id=None, _capability=STORAGE_MUTATION_CAPABILITY)
    env["STARTUP_HARNESS_SETTINGS_REBIND_REGISTRY"] = str(runtime.registry.path)
    for key in (*_LAYOUT_INPUTS, "VAULT_ROOT", "NO_VAULT_MODE"):
        env.pop(key, None)
    return env


def _set_multiline_layout(env: dict[str, str], source: str, keys: tuple[str, ...]) -> None:
    if source == "caller":
        env.update({key: "private-canary\nTTS_ENABLED=1\nUNEXPECTED_FIELD=1" for key in keys})
    else:
        repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
        filename = ".env" if source == "base" else ".env.dev.local"
        (repo / filename).write_text(
            "".join(f"{key}='private-canary\nTTS_ENABLED=1\nUNEXPECTED_FIELD=1'\n" for key in keys),
            encoding="utf-8",
        )


@pytest.mark.parametrize("source", ["caller", "base", "channel", "invalid-legacy-flag"])
def test_idle_startup_ignores_unused_multiline_layout(tmp_path: Path, source: str) -> None:
    env = _prepare_idle_writer(tmp_path)
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    if source == "invalid-legacy-flag":
        env["ALLOW_LEGACY_VAULT"] = "invalid"
        source = "caller"
    _set_multiline_layout(env, source, _LAYOUT_INPUTS)
    status = _wait_writer(_start_writer(env))
    assert status == 0, "unused layout blocked idle startup"
    lines = Path(env["RUNTIME_ENV_PATH"]).read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert len(keys) == len(set(keys))
    assert "WATCHER_ENABLE=0" in lines
    assert not set(keys).intersection((*_LAYOUT_INPUTS, "TTS_ENABLED", "UNEXPECTED_FIELD", "VAULT_ROOT"))
    observed = [json.loads(line) for line in observation.read_text(encoding="utf-8").splitlines()]
    assert observed, "fake Docker was not called"
    assert all(row["TTS_ENABLED"] is None and row["UNEXPECTED_FIELD"] is None for row in observed)
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("private-canary" not in log, "no unused value in log")


@pytest.mark.parametrize("source", ["caller", "base", "channel"])
@pytest.mark.parametrize("key", _LAYOUT_INPUTS)
def test_bound_startup_refuses_multiline_layout(tmp_path: Path, source: str, key: str) -> None:
    env = _writer_env(tmp_path / "startup")
    for field in _LAYOUT_INPUTS:
        env.pop(field, None)
    # A caller cannot turn off validation of a selected vault by claiming idle mode.
    env["NO_VAULT_MODE"] = "1"
    _set_multiline_layout(env, source, (key,))
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    status = _wait_writer(_start_writer(env))
    assert status == 78, "expected bound input refusal"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    _assert_runtime_match(not Path(str(target) + ".writer.lock").exists(), "no writer claim")
    _assert_runtime_match(not Path(env["STARTUP_HARNESS_PROGRESS_PATH"]).exists(), "no Docker before refusal")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: runtime env input refused" in log or
                          "ERROR: runtime environment defaults" in log, "input refusal")
    _assert_runtime_match("private-canary" not in log, "no refused value in log")


@pytest.mark.parametrize("binding", ["channel", "legacy"])
def test_bound_startup_validates_layout_for_selected_vault(tmp_path: Path, binding: str) -> None:
    env = _writer_env(tmp_path / "startup")
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    vault = Path(env.pop("VAULT_ROOT"))
    for field in _LAYOUT_INPUTS:
        env.pop(field, None)
    if binding == "channel":
        (repo / ".env.dev.local").write_text(f"VAULT_ROOT='{vault}'\n", encoding="utf-8")
    else:
        (repo / "vault").symlink_to(vault, target_is_directory=True)
        env["ALLOW_LEGACY_VAULT"] = "1"
    env["NO_VAULT_MODE"] = "1"
    _set_multiline_layout(env, "caller", ("WATCHER_SCOPE_GLOB",))
    target = Path(env["RUNTIME_ENV_PATH"])
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    assert _wait_writer(_start_writer(env)) == 78, "expected selected-vault refusal"
    _assert_runtime_match(target.read_bytes() == previous, "previous target preserved")
    _assert_runtime_match(not Path(str(target) + ".writer.lock").exists(), "no writer claim")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("private-canary" not in log, "no refused value in log")


def test_missing_selected_vault_is_not_idle(tmp_path: Path) -> None:
    env = _writer_env(tmp_path / "startup")
    env["VAULT_ROOT"] = str(tmp_path / "missing-vault")
    env["NO_VAULT_MODE"] = "1"
    target = Path(env["RUNTIME_ENV_PATH"])
    target.write_bytes(b"previous=preserved\n")
    assert _wait_writer(_start_writer(env)) == 1, "missing vault was accepted"
    _assert_runtime_match(target.read_bytes() == b"previous=preserved\n", "previous target preserved")
    log = (Path(env["HOME"]).parent / "startup.log").read_text(encoding="utf-8")
    _assert_runtime_match("ERROR: Vault root is missing" in log, "missing vault refusal")


@pytest.mark.parametrize("record_key", ["VAULT_INBOX_DIR_REL", "OTHER_SETTING", "other.setting: ", "OTHER_SETTING=\u00a0"])
def test_idle_startup_reads_channel_pin_as_logical_records(tmp_path: Path, record_key: str) -> None:
    env = _prepare_idle_writer(tmp_path)
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    config = repo / "config"
    config.unlink()
    (config / "deploy").mkdir(parents=True)
    (config / "runtime.defaults.env").symlink_to(REPO_ROOT / "config/runtime.defaults.env")
    pin = (REPO_ROOT / "config/deploy/dev.env").read_text(encoding="utf-8")
    extra = "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=bad\nUNEXPECTED_FIELD=1\n" if record_key == "VAULT_INBOX_DIR_REL" else ""
    prefix = record_key if record_key.endswith((" ", "\u00a0")) else record_key + "="
    record = (f"{prefix}'unused\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=1\n"
              f"MVR03_PRINCIPAL_CUTOVER=1\n{extra}'\n")
    (config / "deploy/dev.env").write_text(
        record + pin if record_key == "VAULT_INBOX_DIR_REL" else pin + record, encoding="utf-8",
    )
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    assert _wait_writer(_start_writer(env)) == 0, "idle startup failed"
    observed = [json.loads(line) for line in observation.read_text(encoding="utf-8").splitlines()]
    assert observed, "fake Docker was not called"
    assert all(row["MVR03_PRINCIPAL_LOOPBACK_LISTENER"] == "0" and row["MVR03_PRINCIPAL_CUTOVER"] is None and
               row["UNEXPECTED_FIELD"] is None for row in observed)


@pytest.mark.parametrize("mode", ["runtime", "runtime-launcher"])
@pytest.mark.parametrize("directive", ["0", "1"])
@pytest.mark.parametrize("prefix", ["unused", "it\\'s", "escaped\\'"])
def test_runtime_defaults_do_not_export_quoted_continuations(
    tmp_path: Path, mode: str, directive: str, prefix: str,
) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text(
        f"MVR03_PRINCIPAL_CUTOVER={directive}\nOTHER_SETTING='{prefix}\n"
        f"MVR03_PRINCIPAL_CUTOVER={1 - int(directive)}\n'\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" "$2"; '
         'test "${MVR03_PRINCIPAL_CUTOVER:-}" = "$3"', "_", str(defaults), mode, directive],
        cwd=REPO_ROOT, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 0, "quoted continuation changed the cutover directive"


@pytest.mark.parametrize("mode", ["legacy", "logical"])
def test_channel_reader_does_not_require_a_reopened_descriptor(tmp_path: Path, mode: str) -> None:
    pin = tmp_path / "pin.env"
    pin.write_text("DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp/agentic-pkm/app-local.md\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    awk = fake_bin / "awk"
    awk.write_text(
        '#!/bin/sh\nfor argument do\n'
        '  case "$argument" in /dev/fd/*|/proc/self/fd/*) exit 91 ;; esac\n'
        'done\nexec /usr/bin/awk "$@"\n'
    )
    awk.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/instance_state_deployment.sh; '
         '_instance_state_deployment_env_value "$1" DESIGN_HANDOFF_APP_LOCAL_SETTINGS "$2"',
         "_", str(pin), mode],
        cwd=REPO_ROOT, env={"PATH": f"{fake_bin}:{os.environ['PATH']}", "PYTHON": sys.executable},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "/app/tmp/agentic-pkm/app-local.md"


def test_startup_channel_reader_keeps_legacy_deploy_behavior(tmp_path: Path) -> None:
    pin = tmp_path / "pin.env"
    pin.write_text(
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=canonical\nOTHER_SETTING='escaped\\'\n"
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=forged\n'\n", encoding="utf-8",
    )
    command = 'source scripts/lib/instance_state_deployment.sh; _instance_state_deployment_env_value "$1" DESIGN_HANDOFF_APP_LOCAL_SETTINGS'
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    legacy = subprocess.run(["bash", "-c", command, "_", str(pin)], cwd=REPO_ROOT, env=env,
                            capture_output=True, check=False)
    logical = subprocess.run(["bash", "-c", command + " logical", "_", str(pin)], cwd=REPO_ROOT, env=env,
                             capture_output=True, check=False)
    assert legacy.returncode == 2, "default deployment reader changed"
    assert logical.returncode == 0 and logical.stdout.strip() == b"canonical", "startup reader split a record"


@pytest.mark.parametrize("override", [False, True])
def test_companion_rejects_duplicate_channel_pin_before_loading(tmp_path: Path, override: bool) -> None:
    repo = tmp_path / "repo"
    lib = repo / "scripts/lib"
    lib.mkdir(parents=True)
    (repo / "scripts/compose_env.py").symlink_to(REPO_ROOT / "scripts/compose_env.py")
    for name in ("load_env_defaults.sh", "instance_state_deployment.sh", "instance_ownership_host_state.sh"):
        (lib / name).symlink_to(REPO_ROOT / "scripts/lib" / name)
    (lib / "companion_ui_startup.sh").write_bytes((REPO_ROOT / "scripts/lib/companion_ui_startup.sh").read_bytes())
    (repo / "config/deploy").mkdir(parents=True)
    (repo / "config/deploy/dev.env").write_text(
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=bad\n"
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp/agentic-pkm/app-local.md\n", encoding="utf-8",
    )
    if override:
        (repo / ".env.dev.local").write_text(
            "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/tmp/agentic-pkm/app-local.md\n", encoding="utf-8",
        )
    result = subprocess.run(
        ["bash", "-c", "set -e; source scripts/lib/companion_ui_startup.sh; CUI_CHANNEL=dev; cui_load_channel_env"],
        cwd=repo, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 78 and b"duplicate DESIGN_HANDOFF_APP_LOCAL_SETTINGS" in result.stderr


def test_startup_defaults_refuse_unterminated_record_with_assignments(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text("OTHER_SETTING='unfinished\nMVR03_PRINCIPAL_CUTOVER=1\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" "$2"',
         "_", str(defaults), "runtime-launcher"], cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode != 0 and b"unterminated quoted value" in result.stderr


def test_startup_channel_refuses_duplicate_cutover_declarations(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text("MVR03_PRINCIPAL_CUTOVER=0\nMVR03_PRINCIPAL_CUTOVER: 1\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher',
         "_", str(defaults)], cwd=REPO_ROOT, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert b"MVR03_PRINCIPAL_CUTOVER" not in result.stdout + result.stderr


def test_startup_channel_does_not_enable_cutover_from_new_assignment_syntax(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text("MVR03_PRINCIPAL_CUTOVER: 1\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher; '
         'test -z "${MVR03_PRINCIPAL_CUTOVER+x}"', "_", str(defaults)], cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 0


@pytest.mark.parametrize("key", ["MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER"])
def test_startup_channel_refuses_encoded_cutover_authority(tmp_path: Path, key: str) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text(f'{key}="\\0061"\n', encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher',
         "_", str(defaults)], cwd=REPO_ROOT, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert key.encode() not in result.stdout + result.stderr


def test_nonchannel_defaults_keep_existing_escape_semantics(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text('MVR03_PRINCIPAL_CUTOVER="\\0061"\n', encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" runtime-launcher; '
         'printf %s "$MVR03_PRINCIPAL_CUTOVER"', "_", str(defaults)], cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 0 and result.stdout == b"\\0061"


def _stub_prod_vault_name_check(bin_dir: Path) -> None:
    # These probes exercise model and layout loading, not the prod name guard.
    grep = bin_dir / "grep"
    grep.write_text(
        '#!/bin/sh\ncase "${2:-}" in\n'
        "  'midg(å|a)rd') /bin/cat >/dev/null; exit 0 ;;\n"
        'esac\nexec /usr/bin/grep "$@"\n', encoding="utf-8",
    )
    grep.chmod(0o700)


@pytest.mark.parametrize("operator_model", [False, True])
def test_prod_wrapper_preserves_ollama_model_source(tmp_path: Path, operator_model: bool) -> None:
    repo = tmp_path / "repo"
    lib = repo / "scripts/lib"
    lib.mkdir(parents=True)
    (repo / "scripts/prod").mkdir()
    (repo / "scripts/prod/start_midgard_stack.sh").write_bytes(
        (REPO_ROOT / "scripts/prod/start_midgard_stack.sh").read_bytes()
    )
    for name in ("load_env_defaults.sh", "runtime_env_writer.py"):
        (lib / name).symlink_to(REPO_ROOT / "scripts/lib" / name)
    (lib / "heimdal_cold_volume_preflight.sh").write_text("heimdal_cold_volume_preflight() { :; }\n")
    (repo / "scripts/compose_env.py").symlink_to(REPO_ROOT / "scripts/compose_env.py")
    start = repo / "scripts/start_full_system.sh"
    start.write_bytes((REPO_ROOT / "scripts/start_full_system.sh").read_bytes())
    start.chmod(0o700)
    vault = tmp_path / "ExampleVault"
    vault.mkdir()
    (repo / ".env.prod.local").write_text(
        f"VAULT_ROOT='{vault}'\nOLLAMA_MODEL='unused\nUNEXPECTED_FIELD=1\n'\n", encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, target in (("bash", "/bin/bash"), ("dirname", "/usr/bin/dirname"),
                         ("basename", "/usr/bin/basename"), ("tr", "/usr/bin/tr"),
                         ("python3", sys.executable)):
        (bin_dir / name).symlink_to(target)
    _stub_prod_vault_name_check(bin_dir)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "LLM_PROVIDER": "mock"}
    if operator_model:
        env["OLLAMA_MODEL"] = "private-canary\nUNEXPECTED_FIELD=1"
    result = subprocess.run(["/bin/bash", "scripts/prod/start_midgard_stack.sh"], cwd=repo, env=env,
                            capture_output=True, check=False)
    # Docker is intentionally absent: 127 proves the launcher passed input validation.
    assert result.returncode == (78 if operator_model else 127), "model source was misclassified"


@pytest.mark.parametrize("wrapper", ["prod", "companion"])
def test_channel_wrappers_preserve_multiline_layout_records(tmp_path: Path, wrapper: str) -> None:
    repo = tmp_path / "repo"
    lib = repo / "scripts/lib"
    lib.mkdir(parents=True)
    (repo / "scripts/prod").mkdir()
    (lib / "load_env_defaults.sh").symlink_to(REPO_ROOT / "scripts/lib/load_env_defaults.sh")
    (lib / "runtime_env_writer.py").symlink_to(REPO_ROOT / "scripts/lib/runtime_env_writer.py")
    (repo / "scripts/compose_env.py").symlink_to(REPO_ROOT / "scripts/compose_env.py")
    for relative in ("scripts/prod/start_midgard_stack.sh", "scripts/lib/companion_ui_startup.sh"):
        (repo / relative).write_bytes((REPO_ROOT / relative).read_bytes())
    (lib / "heimdal_cold_volume_preflight.sh").write_text("heimdal_cold_volume_preflight() { :; }\n")
    start = repo / "scripts/start_full_system.sh"
    start.write_text('#!/usr/bin/env bash\nexec python3 "$SYNTHETIC_PROBE_SCRIPT"\n')
    start.chmod(0o700)
    vault = tmp_path / "ExampleVault"
    vault.mkdir()
    channel = "prod" if wrapper == "prod" else "dev"
    (repo / f".env.{channel}.local").write_text(
        f"VAULT_ROOT='{vault}'\nVAULT_INBOX_DIR_REL='unused\nTTS_ENABLED=1\nUNEXPECTED_FIELD=1'\n"
        "OLLAMA_MODEL='unused\nmodel continuation\n'\n",
        encoding="utf-8",
    )
    probe = tmp_path / "probe.py"
    result_path = tmp_path / "probe.json"
    probe.write_text(
        'import json, os\nfrom pathlib import Path\n'
        'Path(os.environ["SYNTHETIC_PROBE_RESULT"]).write_text(json.dumps({'
        'key: os.environ.get(key) for key in ("TTS_ENABLED", "UNEXPECTED_FIELD", "VAULT_INBOX_DIR_REL", '
        '"OLLAMA_MODEL", "_PKM_STARTUP_OLLAMA_MODEL_DEFAULT")'
        '}))\n', encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_prod_vault_name_check(bin_dir)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path), "SYNTHETIC_PROBE_SCRIPT": str(probe),
           "SYNTHETIC_PROBE_RESULT": str(result_path)}
    command = (["bash", "scripts/prod/start_midgard_stack.sh"] if wrapper == "prod" else
               ["bash", "-c", 'source scripts/lib/companion_ui_startup.sh; CUI_CHANNEL=dev; '
                'cui_load_channel_env; python3 "$SYNTHETIC_PROBE_SCRIPT"'])
    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, check=False)
    assert result.returncode == 0, "synthetic wrapper failed"
    observed = json.loads(result_path.read_text(encoding="utf-8"))
    assert observed["TTS_ENABLED"] is None and observed["UNEXPECTED_FIELD"] is None
    assert "\nTTS_ENABLED=1\n" in observed["VAULT_INBOX_DIR_REL"]
    assert observed["OLLAMA_MODEL"] is None and "\nmodel continuation\n" in observed["_PKM_STARTUP_OLLAMA_MODEL_DEFAULT"]


@pytest.mark.parametrize("key", ["MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER"])
def test_startup_channel_rejects_residual_carriage_return_before_cutover(tmp_path: Path, key: str) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_bytes(f"{key}=1\r\r\n".encode())
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher',
         "_", str(defaults)], cwd=REPO_ROOT, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert key.encode() not in result.stdout + result.stderr


def test_startup_channel_accepts_crlf_record_terminators(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_bytes(b"MVR03_PRINCIPAL_CUTOVER=1\r\n")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher; '
         'printf %s "$MVR03_PRINCIPAL_CUTOVER"', "_", str(defaults)], cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 0 and result.stdout == b"1"


@pytest.mark.parametrize("key", ["MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER"])
def test_startup_channel_ignores_backslashes_in_cutover_comments(tmp_path: Path, key: str) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text(f"{key}=0 # C:\\fixture\n")
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher; '
         'printf %s "${!2}"', "_", str(defaults), key], cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, check=False,
    )
    assert result.returncode == 0 and result.stdout == b"0"


def test_startup_channel_refuses_encoded_listener_authority(tmp_path: Path) -> None:
    defaults = tmp_path / "defaults.env"
    defaults.write_text('MVR03_PRINCIPAL_LOOPBACK_LISTENER="\\0061"\n')
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/load_env_defaults.sh; load_env_defaults_file "$1" channel-runtime-launcher',
         "_", str(defaults)], cwd=REPO_ROOT, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True, check=False,
    )
    assert result.returncode != 0


@pytest.mark.parametrize("locale", ["C", "en_US.UTF-8"])
@pytest.mark.parametrize("separator", ["\u00a0", "\u2003"])
def test_startup_preserves_legacy_listener_header_authority(tmp_path, locale, separator):
    env = _prepare_idle_writer(tmp_path)
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    config = repo / "config"
    config.unlink()
    (config / "deploy").mkdir(parents=True)
    (config / "runtime.defaults.env").symlink_to(REPO_ROOT / "config/runtime.defaults.env")
    pin = config / "deploy/dev.env"
    pin.write_text(f"MVR03_PRINCIPAL_LOOPBACK_LISTENER{separator}=1\n", encoding="utf-8")
    env["LC_ALL"] = locale
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    baseline = subprocess.run(
        ["bash", "-c", 'source scripts/lib/instance_state_deployment.sh; '
         '_instance_state_deployment_env_value "$1" MVR03_PRINCIPAL_LOOPBACK_LISTENER',
         "_", str(pin)], cwd=REPO_ROOT, env=env, capture_output=True, check=False,
    )
    status = _wait_writer(_start_writer(env))
    if baseline.stdout.strip() == b"1":
        assert status == 0
        observed = [json.loads(line) for line in observation.read_text().splitlines()]
        assert observed and all(row["MVR03_PRINCIPAL_LOOPBACK_LISTENER"] == "1" for row in observed)
    else:
        assert status == 78
        assert not observation.exists()


@pytest.mark.parametrize(("key", "value", "message"), [
    ("MVR03_PRINCIPAL_CUTOVER", '"1"\u00a0 # comment', "unterminated quoted value"),
    ("MVR06_BACKGROUND_CUTOVER", '"1"\u00a0 # comment', "unterminated quoted value"),
    ("MVR03_PRINCIPAL_LOOPBACK_LISTENER", "1\u2003 # comment", "MVR03_PRINCIPAL_LOOPBACK_LISTENER is missing"),
])
def test_startup_does_not_promote_unicode_whitespace_to_authority(tmp_path, key, value, message):
    env = _prepare_idle_writer(tmp_path)
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    config = repo / "config"
    config.unlink()
    (config / "deploy").mkdir(parents=True)
    (config / "runtime.defaults.env").symlink_to(REPO_ROOT / "config/runtime.defaults.env")
    pin = config / "deploy/dev.env"
    listener = "" if key == "MVR03_PRINCIPAL_LOOPBACK_LISTENER" else "MVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n"
    pin.write_text(listener + f"{key}={value}\n", encoding="utf-8")
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    assert _wait_writer(_start_writer(env)) != 0
    assert message in (Path(env["HOME"]).parent / "startup.log").read_text()
    assert not observation.exists()


@pytest.mark.parametrize("first_record", ["# metadata", 'OTHER="note"', ""])
def test_startup_preserves_bom_before_channel_records(tmp_path: Path, first_record: str) -> None:
    env = _prepare_idle_writer(tmp_path)
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    config = repo / "config"
    config.unlink()
    (config / "deploy").mkdir(parents=True)
    (config / "runtime.defaults.env").symlink_to(REPO_ROOT / "config/runtime.defaults.env")
    (config / "deploy/dev.env").write_text(
        f"\ufeff{first_record}\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n", encoding="utf-8",
    )
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    assert _wait_writer(_start_writer(env)) == 0
    assert observation.exists()


@pytest.mark.parametrize("leading", ["\v", "\f", "\x85"])
@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("listener_present", [False, True])
def test_startup_keeps_compose_quoted_continuations_opaque(tmp_path, leading, quote, listener_present):
    env = _prepare_idle_writer(tmp_path)
    repo = Path(env["STARTUP_HARNESS_REPO_ROOT"])
    config = repo / "config"
    config.unlink()
    (config / "deploy").mkdir(parents=True)
    (config / "runtime.defaults.env").symlink_to(REPO_ROOT / "config/runtime.defaults.env")
    record = (
        f"OTHER={leading}{quote}note\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=1\n"
        "MVR03_PRINCIPAL_CUTOVER=1\nMVR06_BACKGROUND_CUTOVER=1\n"
        f"# end{quote}\n"
    )
    if listener_present:
        record += "MVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n"
    (config / "deploy/dev.env").write_bytes(record.encode())
    observation = tmp_path / "docker-env.jsonl"
    env["STARTUP_HARNESS_ENV_OBSERVATION"] = str(observation)
    status = _wait_writer(_start_writer(env))
    if not listener_present:
        assert status == 78, "quoted listener supplied missing authority"
        assert not observation.exists()
    else:
        assert status == 0, "valid listener was refused"
        observed = [json.loads(line) for line in observation.read_text().splitlines()]
        assert observed
        assert all(row["MVR03_PRINCIPAL_LOOPBACK_LISTENER"] == "0" and
                   row["MVR03_PRINCIPAL_CUTOVER"] is None for row in observed)
