"""Merged dev-compose regression contracts for Issues #3659 and #3875."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from app.release_channels.channel_isolation_preflight import (
    _load_compose,
    _resolve_key_through_chain,
    _service_env_file_layers,
)
from tests.deploy.compose_bind_support import effective_create_host_path


REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = REPO_ROOT / "docker-compose.yaml"
DEV_COMPOSE = REPO_ROOT / "docker-compose.dev.yml"
DEPLOY_COMPOSE_WRAPPER = REPO_ROOT / "scripts/lib/deploy_channel_compose.sh"
DEV_DSN = "postgresql+psycopg://app:app@db:5432/app_dev"

RUNTIME_SERVICES = ("api", "worker", "watcher")
MODEL_ACCESS_ENV_FILE = "/etc/yggdrasil/model-access/runtime.env"
MODEL_ACCESS_HOST_IDENTITY = "/etc/yggdrasil/model-access/codex-client"
MODEL_ACCESS_CONTAINER_IDENTITY = "/run/model-access/codex-client"
MODEL_ACCESS_ENV_KEYS = (
    "MODEL_ACCESS_CODEX_VLAN_ENDPOINT",
    "MODEL_ACCESS_CODEX_VLAN_CA_BUNDLE",
    "MODEL_ACCESS_CODEX_VLAN_CLIENT_CERT",
    "MODEL_ACCESS_CODEX_VLAN_CLIENT_KEY",
)
VAULT_BINDING_KEYS = ("VAULT_ROOT", "VAULT_ROOT_DEV")
requires_docker = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="docker executable not found on PATH",
)

# Compose value interpolation tokens: $$, $VAR, ${VAR}, ${VAR:-def}, ${VAR-def}.
_VALUE_VAR_PATTERN = re.compile(
    r"\$(?:(?P<escaped>\$)|(?P<named>[A-Za-z_][A-Za-z0-9_]*)|\{(?P<braced>[^}]*)\})"
)
_BRACED_SIMPLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BRACED_DEFAULT = re.compile(
    r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<colon>:?)-(?P<default>.*)$"
)


def _environment_mapping(service_config: dict) -> dict[str, str]:
    environment = service_config.get("environment") or {}
    if isinstance(environment, dict):
        return {str(key): str(value) for key, value in environment.items()}
    return dict(item.split("=", 1) for item in environment)


def _merged_service_environment(service: str) -> dict[str, str]:
    """Model Compose's mapping merge for one service environment block."""
    base_service = _load_compose(BASE_COMPOSE)["services"][service]
    dev_service = _load_compose(DEV_COMPOSE)["services"][service]

    return {
        **_environment_mapping(base_service),
        **_environment_mapping(dev_service),
    }


def _interpolate_value(expr: str, lookup: Callable[[str], str | None]) -> str:
    """Interpolate a compose `environment:` value the way Compose does.

    Unlike env_file *path* interpolation, an empty result is a legal value
    here — Compose happily renders `${VAULT_ROOT:-}` to an explicit empty
    string, which is exactly the #3875 bug this module guards against.
    """
    out: list[str] = []
    pos = 0
    for match in _VALUE_VAR_PATTERN.finditer(expr):
        out.append(expr[pos:match.start()])
        pos = match.end()
        if match.group("escaped"):
            out.append("$")
            continue
        named = match.group("named")
        if named is not None:
            out.append(lookup(named) or "")
            continue
        braced = match.group("braced") or ""
        if _BRACED_SIMPLE.match(braced):
            out.append(lookup(braced) or "")
            continue
        default_match = _BRACED_DEFAULT.match(braced)
        assert default_match is not None, f"unsupported compose expression: {expr!r}"
        value = lookup(default_match.group("name"))
        if default_match.group("colon"):
            out.append(value if value else default_match.group("default"))
        else:
            out.append(value if value is not None else default_match.group("default"))
    out.append(expr[pos:])
    return "".join(out)


def _read_channel_env_value(env_file: Path, key: str) -> str:
    """Mirror scripts/lib/deploy_channel_compose.sh::_deploy_channel_env_value."""
    if not env_file.is_file():
        return ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line[len(key) + 1:]
    return ""


def _deploy_subshell_environment(
    channel_env_file: Path,
    parent_shell_env: Mapping[str, str],
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, str]:
    """Mirror deploy_channel_compose's governed env pinning for the subshell.

    The wrapper exports WATCHER_RUNTIME_ENV_FILE, the non-secret LLM_PROVIDER
    selector, VAULT_HOST_ROOT, and DEVUI_VM102_RECEIPT_HOST_DIR from the
    governed channel/runtime env files
    (using the channel runtime-env default when the pin omits its path) so a
    stale parent shell cannot swap those selectors. The wrapper
    never passes the runtime env file as a Compose CLI --env-file (that would
    expose its DSNs to interpolation).
    """
    env = dict(parent_shell_env)

    runtime_env_ref = _read_channel_env_value(
        channel_env_file, "WATCHER_RUNTIME_ENV_FILE"
    )
    runtime_env_file: Path | None = None
    if runtime_env_ref:
        candidate = Path(runtime_env_ref)
        runtime_env_file = (
            candidate if candidate.is_absolute() else repo_root / runtime_env_ref
        )
        env["WATCHER_RUNTIME_ENV_FILE"] = runtime_env_ref
    else:
        runtime_env_ref = "./tmp/runtime.env"
        runtime_env_file = repo_root / "tmp/runtime.env"
        env["WATCHER_RUNTIME_ENV_FILE"] = runtime_env_ref

    llm_provider = _read_channel_env_value(channel_env_file, "LLM_PROVIDER")
    if runtime_env_file is not None and runtime_env_file.is_file():
        runtime_llm_provider = _read_channel_env_value(
            runtime_env_file, "LLM_PROVIDER"
        )
        if runtime_llm_provider:
            llm_provider = runtime_llm_provider
    if llm_provider:
        env["LLM_PROVIDER"] = llm_provider
    else:
        env.pop("LLM_PROVIDER", None)

    vault_host_root = _read_channel_env_value(channel_env_file, "VAULT_HOST_ROOT")
    if (
        not vault_host_root
        and runtime_env_file is not None
        and runtime_env_file.is_file()
    ):
        vault_host_root = _read_channel_env_value(runtime_env_file, "VAULT_HOST_ROOT")
    if vault_host_root:
        env["VAULT_HOST_ROOT"] = vault_host_root
    else:
        env.pop("VAULT_HOST_ROOT", None)

    receipt_host_dir = _read_channel_env_value(
        channel_env_file, "DEVUI_VM102_RECEIPT_HOST_DIR"
    )
    if (
        not receipt_host_dir
        and runtime_env_file is not None
        and runtime_env_file.is_file()
    ):
        receipt_host_dir = _read_channel_env_value(
            runtime_env_file, "DEVUI_VM102_RECEIPT_HOST_DIR"
        )
    if receipt_host_dir:
        env["DEVUI_VM102_RECEIPT_HOST_DIR"] = receipt_host_dir
    else:
        env.pop("DEVUI_VM102_RECEIPT_HOST_DIR", None)

    return env


def test_deploy_subshell_environment_uses_dev_runtime_env_default(
    tmp_path: Path,
) -> None:
    """An image-only DEV pin uses the governed default, never ambient state."""
    channel_env = tmp_path / "dev.env"
    channel_env.write_text(
        "APP_IMAGE_TAG=0000000000000000000000000000000000000000\n",
        encoding="utf-8",
    )
    runtime_env = tmp_path / "tmp/runtime.env"
    runtime_env.parent.mkdir()
    runtime_env.write_text("LLM_PROVIDER=governed-provider\n", encoding="utf-8")

    cli_env = _deploy_subshell_environment(
        channel_env,
        {
            "WATCHER_RUNTIME_ENV_FILE": "/hostile/ambient/runtime.env",
            "LLM_PROVIDER": "hostile-provider",
        },
        repo_root=tmp_path,
    )

    assert cli_env["WATCHER_RUNTIME_ENV_FILE"] == "./tmp/runtime.env"
    assert cli_env["LLM_PROVIDER"] == "governed-provider"


def test_deploy_subshell_environment_pins_vm102_receipt_source(
    tmp_path: Path,
) -> None:
    channel_env = tmp_path / "dev.env"
    channel_env.write_text(
        "APP_IMAGE_TAG=0000000000000000000000000000000000000000\n"
        "DEVUI_VM102_RECEIPT_HOST_DIR=/Volumes/builderops-receipts\n",
        encoding="utf-8",
    )

    cli_env = _deploy_subshell_environment(
        channel_env,
        {"DEVUI_VM102_RECEIPT_HOST_DIR": "/hostile/ambient/receipts"},
        repo_root=tmp_path,
    )

    assert cli_env["DEVUI_VM102_RECEIPT_HOST_DIR"] == "/Volumes/builderops-receipts"


def _effective_container_env_value(
    service: str,
    key: str,
    cli_env: Mapping[str, str],
    channel_env_file: Path,
) -> str | None:
    """Render the effective container value for *key* the way Compose does.

    Precedence modeled after the documented Compose semantics:

    1. A key declared in the merged service `environment:` mapping always wins
       over every `env_file:` layer; its value interpolates from the Compose
       CLI environment (invoking shell first, then the CLI --env-file values —
       here the channel env file) and NEVER from a service env_file.
    2. Otherwise the service's env_file chain resolves the key in declaration
       order, later files winning.
    3. Otherwise the key is absent from the container environment.
    """
    def lookup(name: str) -> str | None:
        if name in cli_env:
            return cli_env[name]
        value = _read_channel_env_value(channel_env_file, name)
        return value or None

    merged_environment = _merged_service_environment(service)
    if key in merged_environment:
        return _interpolate_value(merged_environment[key], lookup)

    base_service = _load_compose(BASE_COMPOSE)["services"][service]
    chain = _service_env_file_layers(base_service)
    resolution = _resolve_key_through_chain(key, chain, REPO_ROOT, lookup)
    assert resolution.error is None, resolution.error
    return resolution.value


def _write_deploy_fixtures(
    tmp_path: Path,
    runtime_vault_root: str,
    runtime_vault_root_dev: str,
) -> Path:
    """Write a synthetic channel-env + runtime-env fixture pair.

    Values are synthetic selectors only — never real operator vault paths.
    """
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text(
        f"VAULT_ROOT={runtime_vault_root}\n"
        f"VAULT_ROOT_DEV={runtime_vault_root_dev}\n",
        encoding="utf-8",
    )
    channel_env = tmp_path / "dev.env"
    channel_env.write_text(
        "APP_IMAGE_TAG=0000000000000000000000000000000000000000\n"
        f"WATCHER_RUNTIME_ENV_FILE={runtime_env}\n",
        encoding="utf-8",
    )
    return channel_env


def _render_signboard_deploy_compose(
    tmp_path: Path,
    *,
    signboard_host_root: Path | None,
    vault_host_root: Path | None,
    runtime_signboard_root: str = "",
    force_no_active_vault: bool = False,
    model_access_bindings: dict[str, str] | None = None,
    channel: str = "dev",
    runtime_extra: str = "",
) -> tuple[dict[str, object], Path, bytes]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    runtime_env = tmp_path / "runtime.env"
    runtime_lines = ["LLM_PROVIDER=mock"]
    if vault_host_root is not None:
        runtime_lines.extend(
            (
                "VAULT_ROOT=/app/vault",
                f"VAULT_HOST_ROOT={vault_host_root}",
            )
        )
    if runtime_signboard_root:
        runtime_lines.append(f"SIGNBOARD_ROOT={runtime_signboard_root}")
    runtime_env.write_text("\n".join(runtime_lines) + "\n" + runtime_extra, encoding="utf-8")
    original_runtime_env = runtime_env.read_bytes()

    channel_env = tmp_path / "dev.env"
    channel_env.write_text(
        f"WATCHER_RUNTIME_ENV_FILE={runtime_env}\n"
        "APP_IMAGE_REPOSITORY=ghcr.io/rasmustho/pkm-app\n"
        "APP_IMAGE_TAG=0000000000000000000000000000000000000000\n",
        encoding="utf-8",
    )

    model_env = tmp_path / "model-access.env"
    if model_access_bindings is not None:
        model_env.write_text(
            "".join(f"{key}={value}\n" for key, value in model_access_bindings.items()),
            encoding="utf-8",
        )
    wrapper = tmp_path / "scripts/lib/deploy_channel_compose.sh"
    wrapper.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts/compose_env.py", wrapper.parent.parent / "compose_env.py")
    wrapper.write_text(
        DEPLOY_COMPOSE_WRAPPER.read_text(encoding="utf-8").replace(
            MODEL_ACCESS_ENV_FILE, str(model_env)
        ),
        encoding="utf-8",
    )
    for sibling in ("instance_ownership_host_state.sh", "signboard_root.sh"):
        shutil.copyfile(DEPLOY_COMPOSE_WRAPPER.parent / sibling, wrapper.parent / sibling)
    command = """
set -euo pipefail
source "$1"
if [ "${FORCE_NO_ACTIVE_SIGNBOARD:-0}" = "1" ]; then
  resolve_signboard_root_env() { unset SIGNBOARD_ROOT; }
fi
deploy_channel_compose "$2" "$4" "docker-compose.$4.yml" "pkm-$4-signboard-contract" \
  "$3" config --format json
"""
    home = tmp_path / "home"
    home.mkdir()
    compose_plugin = shutil.which("docker-compose")
    if compose_plugin:
        plugin_dir = home / ".docker/cli-plugins"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "docker-compose").symlink_to(compose_plugin)
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TMPDIR", "PYTHONUSERBASE")
           if key in os.environ}
    env.update(HOME=str(home), XDG_DATA_HOME=str(tmp_path / "xdg"),
               XDG_STATE_HOME=str(tmp_path / "state"), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=str(REPO_ROOT))
    for key in (
        "COMPOSE_FILE",
        "DEPLOY_VAULT_CONTAINER_ROOT",
        "SIGNBOARD_ROOT",
        "VAULT_HOST_ROOT",
        "VAULT_ROOT",
        "WATCHER_RUNTIME_ENV_FILE",
        *MODEL_ACCESS_ENV_KEYS,
    ):
        env.pop(key, None)
    env["INSTANCE_OWNERSHIP_HOST_STATE_DIR"] = str(tmp_path / "instance-ownership")
    if signboard_host_root is not None:
        env["SIGNBOARD_ROOT"] = str(signboard_host_root)
    if force_no_active_vault:
        env["FORCE_NO_ACTIVE_SIGNBOARD"] = "1"

    result = subprocess.run(
        [
            "bash",
            "-c",
            command,
            "signboard-compose-contract",
            str(wrapper),
            str(REPO_ROOT),
            str(channel_env),
            channel,
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout), runtime_env, original_runtime_env


def _rendered_api(compose: dict[str, object]) -> dict[str, object]:
    services = compose["services"]
    assert isinstance(services, dict)
    api = services["api"]
    assert isinstance(api, dict)
    return api


def _rendered_mount_source(service: dict[str, object], target: str) -> str | None:
    volumes = service.get("volumes", [])
    assert isinstance(volumes, list)
    for volume in volumes:
        if isinstance(volume, dict) and volume.get("target") == target:
            source = volume.get("source")
            return str(source) if source is not None else None
    return None


def _rendered_mount(service: dict[str, object], target: str) -> dict[str, object] | None:
    volumes = service.get("volumes", [])
    assert isinstance(volumes, list)
    return next(
        (
            volume
            for volume in volumes
            if isinstance(volume, dict) and volume.get("target") == target
        ),
        None,
    )


def _env_file_entries(service: dict[str, object]) -> list[object]:
    env_files = service.get("env_file", [])
    assert isinstance(env_files, list)
    return env_files


@pytest.fixture
def users_same_path_test_root(tmp_path: Path) -> Path:
    """Provide a /Users root when the host permits same-path mount testing."""
    shared_users = Path("/Users/Shared")
    try:
        shared_users.mkdir(parents=True, exist_ok=True)
        root = shared_users / f"agentic-pkm-signboard-{tmp_path.name}"
        root.mkdir()
    except OSError as exc:
        pytest.skip(f"same-path mount fixture unavailable: {exc}")
    try:
        yield root
    finally:
        unreadable = root / "vault/unreadable"
        if unreadable.exists():
            unreadable.chmod(0o700)
        shutil.rmtree(root)


def test_channel_deploy_supplies_signboard_root(
    tmp_path: Path,
) -> None:
    """The real deploy wrapper renders only a portable, readable board root."""
    wrapper = DEPLOY_COMPOSE_WRAPPER.read_text(encoding="utf-8")
    assert 'source "${_deploy_channel_compose_lib_dir}/signboard_root.sh"' in wrapper

    legacy_vault = tmp_path / "legacy/vault"
    legacy_board = legacy_vault / "BuilderOpsVault/agent-delivery"
    legacy_board.mkdir(parents=True)
    legacy_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "legacy/render",
        signboard_host_root=legacy_board,
        vault_host_root=legacy_vault,
    )
    legacy_api = _rendered_api(legacy_compose)
    legacy_environment = legacy_api["environment"]
    assert isinstance(legacy_environment, dict)
    assert legacy_environment["SIGNBOARD_ROOT"] == (
        "/app/vault/BuilderOpsVault/agent-delivery"
    )
    assert _rendered_mount_source(legacy_api, "/app/vault") == str(legacy_vault)

    nonexistent_board = legacy_vault / "nonexistent"
    nonexistent_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "nonexistent",
        signboard_host_root=nonexistent_board,
        vault_host_root=legacy_vault,
    )
    nonexistent_environment = _rendered_api(nonexistent_compose)["environment"]
    assert isinstance(nonexistent_environment, dict)
    assert nonexistent_environment["SIGNBOARD_ROOT"] is None

    unreadable_board = legacy_vault / "unreadable"
    unreadable_board.mkdir()
    unreadable_board.chmod(0)
    unreadable_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "unreadable",
        signboard_host_root=unreadable_board,
        vault_host_root=legacy_vault,
    )
    unreadable_environment = _rendered_api(unreadable_compose)["environment"]
    assert isinstance(unreadable_environment, dict)
    assert unreadable_environment["SIGNBOARD_ROOT"] is None
    unreadable_board.chmod(0o700)

    stale_root = "/synthetic/stale/signboard"
    no_vault_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "no-vault",
        signboard_host_root=None,
        vault_host_root=None,
        runtime_signboard_root=stale_root,
        force_no_active_vault=True,
    )
    no_vault_environment = _rendered_api(no_vault_compose)["environment"]
    assert isinstance(no_vault_environment, dict)
    assert no_vault_environment["SIGNBOARD_ROOT"] is None

    escaped_vault = tmp_path / "escaped/vault"
    escaped_target = tmp_path / "escaped/outside"
    escaped_vault.mkdir(parents=True)
    escaped_target.mkdir(parents=True)
    escaped_link = escaped_vault / "projection-link"
    escaped_link.symlink_to(escaped_target, target_is_directory=True)
    escaped_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "escaped/render",
        signboard_host_root=escaped_link / "agent-delivery",
        vault_host_root=escaped_vault,
    )
    escaped_environment = _rendered_api(escaped_compose)["environment"]
    assert isinstance(escaped_environment, dict)
    assert escaped_environment["SIGNBOARD_ROOT"] is None


@requires_docker
def test_channel_deploy_supplies_users_same_path_signboard_root_when_available(
    tmp_path: Path,
    users_same_path_test_root: Path,
) -> None:
    """A /Users board keeps its host path when that platform root is writable."""
    same_path_vault = users_same_path_test_root / "vault"
    same_path_board = same_path_vault / "BuilderOpsVault/agent-delivery"
    same_path_board.mkdir(parents=True)

    compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "same-path",
        signboard_host_root=same_path_board,
        vault_host_root=same_path_vault,
    )
    api = _rendered_api(compose)
    environment = api["environment"]
    assert isinstance(environment, dict)
    assert environment["SIGNBOARD_ROOT"] == str(same_path_board)
    assert _rendered_mount_source(api, "/app/vault") is None


@requires_docker
def test_channel_deploy_preserves_vault_binding(tmp_path: Path) -> None:
    """Real Compose rendering preserves runtime-env vault bytes and values."""
    vault_host_root = tmp_path / "selected-vault"
    signboard_host_root = vault_host_root / "BuilderOpsVault/agent-delivery"
    signboard_host_root.mkdir(parents=True)

    compose, runtime_env, original_runtime_env = _render_signboard_deploy_compose(
        tmp_path / "render",
        signboard_host_root=signboard_host_root,
        vault_host_root=vault_host_root,
    )
    api = _rendered_api(compose)
    environment = api["environment"]
    assert isinstance(environment, dict)

    assert environment["VAULT_ROOT"] == "/app/vault"
    assert environment["VAULT_HOST_ROOT"] == str(vault_host_root)
    assert _rendered_mount_source(api, "/app/vault") == str(vault_host_root)
    assert runtime_env.read_bytes() == original_runtime_env


def test_dev_migrate_uses_app_dev_dsn() -> None:
    """The one-shot migration gate must target the same DB as dev services."""
    migrate_environment = _merged_service_environment("migrate")

    assert migrate_environment["DATABASE_URL"] == DEV_DSN
    assert migrate_environment["DB_DSN"] == DEV_DSN
    assert "/app_dev" in migrate_environment["DATABASE_URL"]
    assert "/app_dev" in migrate_environment["DB_DSN"]


def test_dev_runtime_services_forward_deploy_vault_bindings() -> None:
    """Vault selection rides the governed env_file chain, never an overlay key.

    A `VAULT_ROOT: ${VAULT_ROOT:-}` style key in the dev overlay is the #3875
    bug: Compose resolves `environment:` interpolations from the CLI shell
    only (the deploy wrapper deliberately never passes the runtime env file
    as a CLI --env-file), so during `deploy_channel.sh deploy dev` the key
    renders as an explicit empty string and overrides — blanks — the binding
    the base compose's env_file chain (config/runtime.defaults.env + the
    WATCHER_RUNTIME_ENV_FILE layer) supplies. The overlay must therefore not
    declare these keys at all.
    """
    for service in RUNTIME_SERVICES:
        merged_environment = _merged_service_environment(service)
        for key in VAULT_BINDING_KEYS:
            assert key not in merged_environment, (
                f"{service}.environment declares {key}; an interpolated overlay "
                "key blanks the governed runtime-env vault binding (#3875)"
            )

        base_service = _load_compose(BASE_COMPOSE)["services"][service]
        layer_paths = [
            layer.path_expr for layer in _service_env_file_layers(base_service)
        ]
        assert "./config/runtime.defaults.env" in layer_paths
        assert any("WATCHER_RUNTIME_ENV_FILE" in path for path in layer_paths), (
            f"{service} lost the WATCHER_RUNTIME_ENV_FILE env_file layer that "
            "carries the vault binding"
        )


@requires_docker
def test_model_access_bindings_are_optional_and_scoped_to_product_callers(
    tmp_path: Path,
) -> None:
    compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "model-access-render",
        signboard_host_root=None,
        vault_host_root=None,
    )
    services = compose["services"]
    assert isinstance(services, dict)
    overlay_services = _load_compose(DEV_COMPOSE)["services"]
    assert isinstance(overlay_services, dict)

    for name in RUNTIME_SERVICES:
        service = services[name]
        assert isinstance(service, dict)
        overlay_service = overlay_services[name]
        overlay_environment = overlay_service.get("environment")
        assert isinstance(overlay_environment, dict)
        assert set(MODEL_ACCESS_ENV_KEYS).issubset(overlay_environment)
        for key in MODEL_ACCESS_ENV_KEYS:
            assert overlay_environment[key] == f"${{{key}:-}}"
        assert not any(
            (entry.get("path") if isinstance(entry, dict) else entry)
            == MODEL_ACCESS_ENV_FILE
            for entry in _env_file_entries(overlay_service)
        )
        mount = _rendered_mount(service, MODEL_ACCESS_CONTAINER_IDENTITY)
        assert mount is not None
        assert mount["source"] == MODEL_ACCESS_HOST_IDENTITY
        assert mount["read_only"] is True
        bind = mount.get("bind")
        assert isinstance(bind, dict)
        assert effective_create_host_path(bind) is True

    for name, service in overlay_services.items():
        if name in RUNTIME_SERVICES:
            continue
        service_environment = service.get("environment", {})
        assert isinstance(service_environment, dict)
        assert not set(MODEL_ACCESS_ENV_KEYS).intersection(service_environment), name
        assert not any(
            (entry.get("path") if isinstance(entry, dict) else entry)
            == MODEL_ACCESS_ENV_FILE
            for entry in _env_file_entries(service)
        ), name

    for name, service in services.items():
        if name in RUNTIME_SERVICES:
            continue
        assert _rendered_mount(service, MODEL_ACCESS_CONTAINER_IDENTITY) is None, name


def test_deploy_channel_preserves_runtime_env_vault_bindings(tmp_path: Path) -> None:
    """A dev deploy render keeps the runtime-env vault selectors non-empty.

    Models `scripts/deploy_channel.sh deploy dev` via deploy_channel_compose:
    the channel env file points WATCHER_RUNTIME_ENV_FILE at a runtime env file
    carrying vault selectors, and the rendered api/worker/watcher container
    environment must keep those selectors non-empty (Issue #3875 AC 1).
    """
    runtime_vault_root = "/synthetic/runtime-env/vault"
    runtime_vault_root_dev = "/synthetic/runtime-env/vault-dev"
    channel_env = _write_deploy_fixtures(
        tmp_path, runtime_vault_root, runtime_vault_root_dev
    )

    cli_env = _deploy_subshell_environment(channel_env, parent_shell_env={})

    expected = {
        "VAULT_ROOT": runtime_vault_root,
        "VAULT_ROOT_DEV": runtime_vault_root_dev,
    }
    for service in RUNTIME_SERVICES:
        for key, expected_value in expected.items():
            effective = _effective_container_env_value(
                service, key, cli_env, channel_env
            )
            assert effective, (
                f"{service} rendered an empty/absent {key}: the deploy blanked "
                "the runtime-env vault binding (#3875)"
            )
            assert effective == expected_value


def test_deploy_channel_runtime_env_vault_binding_ignores_parent_shell_stale_value(
    tmp_path: Path,
) -> None:
    """A stale parent shell cannot override the governed vault selection.

    The deploy wrapper pins WATCHER_RUNTIME_ENV_FILE from the governed channel
    env file, and the overlay declares no VAULT_ROOT/VAULT_ROOT_DEV
    interpolation keys — so stale parent-shell vault selectors have no path
    into the rendered container environment (Issue #3875 AC 2).
    """
    governed_vault_root = "/synthetic/governed/vault"
    governed_vault_root_dev = "/synthetic/governed/vault-dev"
    channel_env = _write_deploy_fixtures(
        tmp_path, governed_vault_root, governed_vault_root_dev
    )

    stale_runtime_env = tmp_path / "stale-runtime.env"
    stale_runtime_env.write_text(
        "VAULT_ROOT=/synthetic/stale-shell/vault\n"
        "VAULT_ROOT_DEV=/synthetic/stale-shell/vault-dev\n",
        encoding="utf-8",
    )
    stale_parent_shell = {
        "VAULT_ROOT": "/synthetic/stale-shell/vault",
        "VAULT_ROOT_DEV": "/synthetic/stale-shell/vault-dev",
        # A stale runtime-env pointer must lose to the governed channel value.
        "WATCHER_RUNTIME_ENV_FILE": str(stale_runtime_env),
    }

    cli_env = _deploy_subshell_environment(channel_env, stale_parent_shell)
    assert cli_env["WATCHER_RUNTIME_ENV_FILE"] != str(stale_runtime_env)

    expected = {
        "VAULT_ROOT": governed_vault_root,
        "VAULT_ROOT_DEV": governed_vault_root_dev,
    }
    for service in RUNTIME_SERVICES:
        for key, expected_value in expected.items():
            effective = _effective_container_env_value(
                service, key, cli_env, channel_env
            )
            assert effective == expected_value
            assert effective != stale_parent_shell[key], (
                f"{service} rendered the stale parent-shell {key}: ambient shell "
                "state overrode the governed channel selection (#3875)"
            )


@requires_docker
@pytest.mark.parametrize("channel", ["dev", "test"])
def test_tailnet_model_access_is_scoped_to_product_callers(tmp_path: Path, channel: str) -> None:
    keys = {"MODEL_ACCESS_EXECUTOR_PATH": "tailnet_mtls", "MODEL_ACCESS_CODEX_TAILNET_ENDPOINT": "https://100.100.20.30:9443"}
    bindings = {**keys, "MODEL_ACCESS_CODEX_VLAN_CA_BUNDLE": "/run/model-access/ca.pem", "MODEL_ACCESS_CODEX_VLAN_CLIENT_CERT": "/run/model-access/client.pem", "MODEL_ACCESS_CODEX_VLAN_CLIENT_KEY": "/run/model-access/client.key"}
    compose, _, _ = _render_signboard_deploy_compose(tmp_path / "tailnet", signboard_host_root=None, vault_host_root=None, model_access_bindings=bindings, channel=channel)
    for name, service in compose["services"].items():
        env = service.get("environment", {})
        if name in RUNTIME_SERVICES:
            assert all(env.get(key) == value for key, value in keys.items())
        else:
            assert not set(keys).intersection(env), name
    prod = _load_compose(REPO_ROOT / "docker-compose.prod.yml")["services"]
    for service in prod.values():
        assert not set(keys).intersection(service.get("environment", {}))
    default_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "default", signboard_host_root=None, vault_host_root=None, channel=channel,
    )
    for service in default_compose["services"].values():
        assert not set(keys).intersection(service.get("environment", {}))
    vlan_bindings = {key: value for key, value in bindings.items() if key not in keys}
    vlan_bindings.update(MODEL_ACCESS_EXECUTOR_PATH="vlan", MODEL_ACCESS_CODEX_VLAN_ENDPOINT="https://192.0.2.25:8443")
    vlan_compose, _, _ = _render_signboard_deploy_compose(
        tmp_path / "vlan", signboard_host_root=None, vault_host_root=None,
        model_access_bindings=vlan_bindings, channel=channel,
    )
    for name, service in vlan_compose["services"].items():
        env = service.get("environment", {})
        assert not set(keys).intersection(env), name
        if name in RUNTIME_SERVICES:
            assert env["MODEL_ACCESS_CODEX_VLAN_ENDPOINT"] == vlan_bindings["MODEL_ACCESS_CODEX_VLAN_ENDPOINT"]


@requires_docker
@pytest.mark.parametrize("channel", ["dev", "test", "prod"])
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("untrusted_selection", ["tailnet_mtls", "previously-unknown"])
def test_generic_runtime_cannot_select_tailnet_or_forward_its_values(
    tmp_path: Path, channel: str, protected: bool, untrusted_selection: str
) -> None:
    """Exercise the actual wrapper and Compose dotenv handling in every channel."""
    keys = {
        "MODEL_ACCESS_EXECUTOR_PATH": "tailnet_mtls",
        "MODEL_ACCESS_CODEX_TAILNET_ENDPOINT": "https://100.100.20.30:9443",
    }
    bindings = {
        **keys,
        "MODEL_ACCESS_CODEX_VLAN_CA_BUNDLE": "/run/model-access/ca.pem",
        "MODEL_ACCESS_CODEX_VLAN_CLIENT_CERT": "/run/model-access/client.pem",
        "MODEL_ACCESS_CODEX_VLAN_CLIENT_KEY": "/run/model-access/client.key",
    }
    # Include export, colon, whitespace and a multiline quoted unrelated value;
    # sanitizing lines as though dotenv were a simple properties file corrupts it.
    extra = (
        "UNRELATED='first\nMODEL_ACCESS_EXECUTOR_PATH=inside-value\nlast'\n"
        f"export MODEL_ACCESS_EXECUTOR_PATH = {untrusted_selection}\n"
        "MODEL_ACCESS_CODEX_TAILNET_ENDPOINT: https://100.101.20.30:9443\n"
    )
    compose, runtime, original = _render_signboard_deploy_compose(
        tmp_path,
        signboard_host_root=None,
        vault_host_root=None,
        model_access_bindings=bindings if protected else None,
        channel=channel,
        runtime_extra=extra,
    )
    assert runtime.read_bytes() == original
    for name, service in compose["services"].items():
        env = service.get("environment", {})
        if channel == "prod" and name in {
            "api", "worker", "watcher", "migrate", "source-identity-db-witness",
            "instance-state-init", "heimdal-capture-watch",
        }:
            assert env["MODEL_ACCESS_EXECUTOR_PATH"] == untrusted_selection
            assert env["MODEL_ACCESS_CODEX_TAILNET_ENDPOINT"] == "https://100.101.20.30:9443"
        elif name in RUNTIME_SERVICES and protected and channel != "prod":
            assert all(env.get(key) == value for key, value in keys.items())
        else:
            assert all(env.get(key) in (None, "") for key in keys), name
        if name in RUNTIME_SERVICES:
            assert env["UNRELATED"] == "first\nMODEL_ACCESS_EXECUTOR_PATH=inside-value\nlast"


def test_all_generic_runtime_consumers_have_tailnet_value_overrides() -> None:
    consumers = set()
    for compose_file in [BASE_COMPOSE, *REPO_ROOT.glob("docker-compose.*.yml")]:
        services = _load_compose(compose_file).get("services", {})
        consumers.update(
            name for name, service in services.items()
            if "WATCHER_RUNTIME_ENV_FILE" in str(service.get("env_file", []))
        )
    assert consumers == {
        "api", "worker", "watcher", "migrate", "source-identity-db-witness",
        "instance-state-init", "heimdal-capture-watch",
    }
