from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_HELPER = REPO_ROOT / "scripts/lib/deploy_channel_compose.sh"
DEPLOY_SCRIPT = REPO_ROOT / "scripts/deploy_channel.sh"
IMAGE_SHA = "fff07f13665d7e79270e20f8453b06da7b9f53d7"
requires_docker = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="docker executable not found on PATH",
)


def _render_deploy_compose(
    tmp_path: Path,
    *,
    channel: str,
    explicit_vault: bool,
    selected_vault: Path | None = None,
    scalar_rollback: bool = False,
) -> dict[str, object]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    runtime_env = tmp_path / f"{channel}-runtime.env"
    runtime_lines = [
        "LLM_PROVIDER=mock",
        "DEPLOY_RUNTIME_SENTINEL=governed",
        "DATABASE_URL=postgresql+psycopg://app:app@db:5432/runtime_cross_channel",
        "DB_DSN=postgresql+psycopg://app:app@db:5432/runtime_cross_channel",
        f"WATCHER_ENABLE={'1' if channel == 'test' else '0'}",
        "WATCHER_VAULT_PATH=/app/vault" if channel == "test" else "WATCHER_VAULT_PATH=",
    ]
    selected_vault = selected_vault or tmp_path / "selected-vault"
    if explicit_vault:
        if selected_vault.is_relative_to(tmp_path):
            selected_vault.mkdir()
        runtime_lines.append(f"VAULT_HOST_ROOT={selected_vault}")
    runtime_env.write_text("\n".join(runtime_lines) + "\n", encoding="utf-8")

    channel_env = tmp_path / f"{channel}.env"
    channel_env.write_text(
        "\n".join(
            [
                f"WATCHER_RUNTIME_ENV_FILE={runtime_env}",
                "APP_IMAGE_REPOSITORY=ghcr.io/rasmustho/pkm-app",
                f"APP_IMAGE_TAG={IMAGE_SHA}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    overlay = f"docker-compose.{channel}.yml"
    project = f"pkm-{channel}-deploy-contract"
    command = f"""
set -euo pipefail
source {COMPOSE_HELPER!s}
deploy_channel_compose \
  {REPO_ROOT!s} \
  {channel} \
  {overlay} \
  {project} \
  {channel_env!s} \
  config --format json
"""
    env = os.environ.copy()
    hostile_vault = tmp_path / "hostile-parent-vault"
    hostile_vault.mkdir()
    hostile_runtime_env = tmp_path / "hostile-parent-runtime.env"
    hostile_runtime_env.write_text(
        "DEPLOY_RUNTIME_SENTINEL=hostile\n"
        "DATABASE_URL=postgresql+psycopg://app:app@db:5432/hostile_parent\n"
        "DB_DSN=postgresql+psycopg://app:app@db:5432/hostile_parent\n",
        encoding="utf-8",
    )
    for key in (
        "COMPOSE_FILE",
        "VAULT_ROOT",
        "VAULT_ROOT_TEST",
        "WATCHER_ENABLE",
        "WATCHER_VAULT_PATH",
    ):
        env.pop(key, None)
    env["VAULT_HOST_ROOT"] = str(hostile_vault)
    env["WATCHER_RUNTIME_ENV_FILE"] = str(hostile_runtime_env)
    env["DEPLOY_VAULT_CONTAINER_ROOT"] = str(hostile_vault)
    if scalar_rollback:
        scalar_root = tmp_path / "scalar-selected-vault"
        scalar_root.mkdir()
        scalar_htpasswd = tmp_path / "scalar.htpasswd"
        scalar_htpasswd.write_text("operator:hash\n", encoding="utf-8")
        ownership_root = tmp_path / "instance-ownership"
        ownership_root.mkdir()
        env.update(
            {
                "MVR01C_SCALAR_ROLLBACK": "1",
                "SCALAR_ROLLBACK_GUARD_IMAGE": (
                    f"ghcr.io/rasmustho/pkm-app:{IMAGE_SHA}"
                ),
                "SCALAR_ROLLBACK_PREVIOUS_IMAGE": (
                    "ghcr.io/rasmustho/pkm-app:previous-scalar"
                ),
                "SCALAR_ROLLBACK_VAULT_BINDING_ID": "binding-explicit",
                "SCALAR_ROLLBACK_VAULT_ROOT": str(scalar_root),
                "SCALAR_ROLLBACK_HTPASSWD": str(scalar_htpasswd),
                "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
                "PKM_ENVIRONMENT": channel,
                "SCALAR_ROLLBACK_BIND_HOST": "0.0.0.0",
            }
        )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _services(compose: dict[str, object]) -> dict[str, dict[str, object]]:
    services = compose["services"]
    assert isinstance(services, dict)
    return services  # type: ignore[return-value]


def _environment(service: dict[str, object]) -> dict[str, str]:
    environment = service["environment"]
    assert isinstance(environment, dict)
    return {str(key): str(value) for key, value in environment.items()}


def _mount_source(service: dict[str, object], target: str) -> str | None:
    volumes = service.get("volumes", [])
    assert isinstance(volumes, list)
    for volume in volumes:
        if isinstance(volume, dict) and volume.get("target") == target:
            source = volume.get("source")
            return str(source) if source is not None else None
    return None


def _mount_is_read_only(service: dict[str, object], target: str) -> bool:
    volumes = service.get("volumes", [])
    assert isinstance(volumes, list)
    for volume in volumes:
        if isinstance(volume, dict) and volume.get("target") == target:
            return volume.get("read_only") is True
    return False


@requires_docker
def test_explicit_vault_overlay_parses_without_interpolation() -> None:
    subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(REPO_ROOT / "docker-compose.yaml"),
            "-f",
            str(REPO_ROOT / "docker-compose.legacy-vault.yml"),
            "config",
            "--no-interpolate",
            "--no-env-resolution",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


@requires_docker
def test_ci_vault_identity_overlay_is_finalizer_only(tmp_path: Path) -> None:
    vault_root = tmp_path / "ci-vault"
    ownership_root = tmp_path / "instance-ownership"
    vault_root.mkdir()
    ownership_root.mkdir()
    identity_overlay = tmp_path / "ci-vault-identity.yml"
    identity_overlay.write_text(
        "services:\n"
        "  instance-state-init:\n"
        "    volumes:\n"
        "      - type: bind\n"
        f'        source: "{vault_root}"\n'
        f'        target: "{vault_root}"\n'
        "        read_only: true\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update(
        {
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership_root),
            "LLM_PROVIDER": "mock",
            "VAULT_HOST_ROOT": str(vault_root),
        }
    )
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(REPO_ROOT / "docker-compose.yaml"),
            "-f",
            str(REPO_ROOT / "docker-compose.legacy-vault.yml"),
            "-f",
            str(identity_overlay),
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    services = _services(json.loads(result.stdout))

    finalizer = services["instance-state-init"]
    assert _mount_source(finalizer, str(vault_root)) == str(vault_root)
    assert _mount_is_read_only(finalizer, str(vault_root))
    for service_name in ("api", "worker", "watcher"):
        assert _mount_source(services[service_name], str(vault_root)) is None


@requires_docker
def test_deploy_channel_test_no_vault_keeps_idle_overlay_set(tmp_path: Path) -> None:
    services = _services(
        _render_deploy_compose(tmp_path, channel="test", explicit_vault=False)
    )

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") is None
        assert "VAULT_ROOT" not in env
        assert "VAULT_ROOT_TEST" not in env
        assert env["WATCHER_ENABLE"] == "0"
        assert env["WATCHER_VAULT_PATH"] == ""
        assert env["DEPLOY_RUNTIME_SENTINEL"] == "governed"
        assert service["image"] == f"ghcr.io/rasmustho/pkm-app:{IMAGE_SHA}"

    assert _mount_source(services["instance-state-init"], "/app/vault") is None


@requires_docker
def test_deploy_channel_test_explicit_vault_uses_governed_overlay_order(
    tmp_path: Path,
) -> None:
    services = _services(
        _render_deploy_compose(tmp_path, channel="test", explicit_vault=True)
    )
    selected_vault = str(tmp_path / "selected-vault")

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") == selected_vault
        assert env["VAULT_ROOT"] == "/app/vault"
        assert env["VAULT_ROOT_TEST"] == "/app/vault"
        assert env["WATCHER_ENABLE"] == "1"
        assert env["WATCHER_VAULT_PATH"] == "/app/vault"
        assert env["DEPLOY_RUNTIME_SENTINEL"] == "governed"
        assert service["image"] == f"ghcr.io/rasmustho/pkm-app:{IMAGE_SHA}"

    finalizer = services["instance-state-init"]
    assert _mount_source(finalizer, "/app/vault") is None
    assert _mount_source(finalizer, "/app/selected-vault") is None

    migrate = _environment(services["migrate"])
    assert migrate["DATABASE_URL"].endswith("/app_test")
    assert migrate["DB_DSN"].endswith("/app_test")
    assert migrate["LLM_PROVIDER"] == "mock"


@requires_docker
def test_deploy_channel_non_test_explicit_vault_uses_legacy_overlay_only(
    tmp_path: Path,
) -> None:
    services = _services(
        _render_deploy_compose(tmp_path, channel="prod", explicit_vault=True)
    )
    selected_vault = str(tmp_path / "selected-vault")

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") == selected_vault
        assert env["VAULT_ROOT"] == "/app/vault"
        assert env["WATCHER_ENABLE"] == "0"
        assert env["DEPLOY_RUNTIME_SENTINEL"] == "governed"
        assert env["DATABASE_URL"].endswith("/app")
        assert env["DB_DSN"].endswith("/app")

    finalizer = services["instance-state-init"]
    assert _mount_source(finalizer, "/app/vault") is None
    assert _mount_source(finalizer, "/app/selected-vault") is None


@requires_docker
def test_full_host_vault_does_not_add_deadlocking_duplicate_legacy_mount(
    tmp_path: Path,
) -> None:
    selected_vault = Path(
        "/Users/operator/Library/Mobile Documents/"
        "iCloud~md~obsidian/Documents/selected-vault"
    )
    services = _services(
        _render_deploy_compose(
            tmp_path,
            channel="dev",
            explicit_vault=True,
            selected_vault=selected_vault,
        )
    )

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") is None
        assert _mount_source(service, "/Users") == "/Users"
        assert env["VAULT_ROOT"] == str(selected_vault)
        assert env["VAULT_ROOT_DEV"] == str(selected_vault)
        assert env["WATCHER_VAULT_PATH"] == str(selected_vault)


@requires_docker
def test_deploy_channel_linux_srv_vault_uses_exact_host_path_overlay(
    tmp_path: Path,
) -> None:
    selected_vault = Path("/srv/ygg-dev/vault/selected-vault")
    services = _services(
        _render_deploy_compose(
            tmp_path,
            channel="dev",
            explicit_vault=True,
            selected_vault=selected_vault,
        )
    )

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, str(selected_vault)) == str(selected_vault)
        assert _mount_source(service, "/srv") is None
        assert _mount_source(service, "/app/vault") is None
        assert env["VAULT_ROOT"] == str(selected_vault)
        assert env["VAULT_ROOT_DEV"] == str(selected_vault)
        assert env["WATCHER_VAULT_PATH"] == str(selected_vault)

    finalizer = services["instance-state-init"]
    assert _mount_source(finalizer, str(selected_vault)) is None
    assert _mount_source(finalizer, "/srv") is None


@requires_docker
def test_deploy_channel_noncanonical_aliases_keep_legacy_vault_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical_root = "/srv/ygg-dev/vault/selected-vault"
    pythonpath = tmp_path / "pythonpath"
    pythonpath.mkdir()
    (pythonpath / "sitecustomize.py").write_text(
        "import os\n"
        "_realpath = os.path.realpath\n"
        f"_aliases = {{'/srv/alias': {canonical_root!r}, "
        f"'/Users/selected-vault': {canonical_root!r}, "
        f"'/Volumes/selected-vault': {canonical_root!r}}}\n"
        "def _realpath_with_aliases(path, *args, **kwargs):\n"
        "    return _aliases.get(os.fspath(path), _realpath(path, *args, **kwargs))\n"
        "os.path.realpath = _realpath_with_aliases\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(pythonpath))

    selectors = (
        "/srv/alias",
        "/Users/selected-vault",
        "/Volumes/selected-vault",
        "/srv/ygg-dev/vault/../vault/selected-vault",
    )
    for index, selector in enumerate(selectors):
        services = _services(
            _render_deploy_compose(
                tmp_path / str(index),
                channel="dev",
                explicit_vault=True,
                selected_vault=Path(selector),
            )
        )
        api = services["api"]
        env = _environment(api)
        assert _mount_source(api, "/app/vault") == selector
        assert _mount_source(api, canonical_root) is None
        assert env["VAULT_ROOT"] == "/app/vault"


@requires_docker
def test_scalar_rollback_overrides_full_host_environment_selectors(
    tmp_path: Path,
) -> None:
    services = _services(
        _render_deploy_compose(
            tmp_path,
            channel="dev",
            explicit_vault=True,
            selected_vault=Path("/Users/operator/selected-vault"),
            scalar_rollback=True,
        )
    )
    api = services["api"]
    env = _environment(api)

    assert env["VAULT_ROOT"] == "/app/selected-vault"
    assert env["VAULT_ROOT_DEV"] == "/app/selected-vault"
    assert env["VAULT_ROOT_TEST"] == "/app/selected-vault"
    assert env["WATCHER_VAULT_PATH"] == "/app/selected-vault"
    assert _mount_source(api, "/app/selected-vault") == str(
        tmp_path / "scalar-selected-vault"
    )
    assert _mount_source(api, "/Users") is None
    assert api.get("ports", []) == []
    init = services["instance-state-init"]
    expected_policy_mounts = {
        "/run/scalar-rollback-policy/docker-compose.yaml": (
            REPO_ROOT / "docker-compose.yaml"
        ),
        "/run/scalar-rollback-policy/docker-compose.scalar-rollback.yml": (
            REPO_ROOT / "docker-compose.scalar-rollback.yml"
        ),
        "/run/scalar-rollback-policy/nginx.conf": (
            REPO_ROOT / "ops/scalar-rollback/nginx.conf"
        ),
    }
    for target, source in expected_policy_mounts.items():
        assert _mount_source(init, target) == str(source)
        assert _mount_is_read_only(init, target)
    gateway_ports = services["scalar-rollback-gateway"]["ports"]
    assert isinstance(gateway_ports, list)
    assert gateway_ports[0]["host_ip"] == "127.0.0.1"


@requires_docker
def test_symlink_outside_full_host_mount_does_not_select_native_path_overlay(
    tmp_path: Path,
) -> None:
    selected_vault = tmp_path / "selected-vault-link"
    selected_vault.symlink_to(
        "/Users/operator/Library/Mobile Documents/"
        "iCloud~md~obsidian/Documents/selected-vault",
        target_is_directory=True,
    )
    services = _services(
        _render_deploy_compose(
            tmp_path / "render",
            channel="dev",
            explicit_vault=True,
            selected_vault=selected_vault,
        )
    )

    for service_name in ("api", "worker", "watcher"):
        service = services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") == str(selected_vault)
        assert env["VAULT_ROOT"] == "/app/vault"
        assert env["WATCHER_VAULT_PATH"] == ""


@requires_docker
def test_test_overlay_selection_preserves_idle_and_explicit_vault_modes(
    tmp_path: Path,
) -> None:
    for channel in ("dev", "test"):
        idle_services = _services(
            _render_deploy_compose(
                tmp_path / channel,
                channel=channel,
                explicit_vault=False,
            )
        )
        for service_name in ("api", "worker", "watcher"):
            service = idle_services[service_name]
            env = _environment(service)
            assert _mount_source(service, "/app/vault") is None
            assert "VAULT_ROOT" not in env
            assert "VAULT_ROOT_TEST" not in env
            assert env["WATCHER_ENABLE"] == "0"
            assert env["WATCHER_VAULT_PATH"] == ""

    full_host_vault = Path("/Volumes/External/selected-test-vault")
    explicit_services = _services(
        _render_deploy_compose(
            tmp_path / "explicit-test",
            channel="test",
            explicit_vault=True,
            selected_vault=full_host_vault,
        )
    )
    for service_name in ("api", "worker", "watcher"):
        service = explicit_services[service_name]
        env = _environment(service)
        assert _mount_source(service, "/app/vault") is None
        assert env["VAULT_ROOT"] == str(full_host_vault)
        assert env["VAULT_ROOT_TEST"] == str(full_host_vault)
        assert env["WATCHER_ENABLE"] == "1"
        assert env["WATCHER_VAULT_PATH"] == str(full_host_vault)


def test_deploy_and_rollback_share_vault_overlay_selection() -> None:
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    # Match the wrapper invocation independently of the selector preflight.
    assert len(re.findall(r"^\s*deploy_channel_compose\s*\\\s*$", script, re.MULTILINE)) == 1
    assert "pull_channel_images()" in script
    assert 'compose pull "${services[@]}"' in script
    assert 'runtime_services+=(heimdal-capture-watch)' in script
    assert 'compose up -d --force-recreate "${runtime_services[@]}" companion-ui' in script
    assert 'if [ "${action}" = "rollback" ]' in script
