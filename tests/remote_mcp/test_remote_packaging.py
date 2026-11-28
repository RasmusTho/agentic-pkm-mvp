"""ADR-0070 remote MCP packaging and opt-in launch configuration (#6692)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.remote_mcp import compose_overlay
from app.remote_mcp.compose_overlay import (
    ADMIN_SERVICE,
    CONTAINER_STATE_DIR,
    REMOTE_SERVICES,
    OverlayError,
    render_overlay,
)

REPO = Path(__file__).resolve().parents[2]
STATE = "/srv/example-channel/remote-mcp"
IMAGE = "ghcr.io/example/pkm-app:0123456789abcdef@sha256:" + "a" * 64
FAKE_SECRET = "ghp_fake_token_for_tests_only"


def _resolved() -> dict:
    """A trimmed `docker compose config --format json` of a channel stack."""

    return {
        "name": "pkm-example",
        "services": {
            "db": {"image": "pgvector/pgvector:pg16"},
            "api": {
                "image": IMAGE,
                "user": "1000:1000",
                "working_dir": "/app",
                "build": {"context": "."},
                "ports": [{"target": 8000, "published": "18001", "protocol": "tcp"}],
                "healthcheck": {"test": ["CMD", "true"]},
                "depends_on": {"db": {"condition": "service_healthy"}},
                "command": ["/bin/bash", "-c", "exec bash /app/scripts/start_api.sh"],
                "environment": {
                    "DATABASE_PASSWORD_FILE": "/run/secrets/postgres_password",
                    "VAULT_ROOT": "/srv/vault",
                    "PKM_ENVIRONMENT": "dev",
                    # What `compose config` inlines from a host-secret env_file layer.
                    "GITHUB_TOKEN": FAKE_SECRET,
                },
                "secrets": [{"source": "postgres_password"}],
                "volumes": [
                    {"type": "volume", "source": "instance-state", "target": "/app/instance-state"},
                    {"type": "bind", "source": "/srv/vault", "target": "/srv/vault"},
                ],
                "networks": {"default": None},
                "logging": {"driver": "json-file"},
            },
        },
        "secrets": {"postgres_password": {"file": "/run/example/pg"}},
        "volumes": {"instance-state": {"name": "pkm-example_instance-state"}},
    }


def _render(resolved: dict | None = None, **overrides) -> dict:
    params = {
        "state_dir": STATE,
        "public_port": 18471,
        "consent_port": 18472,
        "expect_image": IMAGE,
        **overrides,
    }
    return render_overlay(resolved or _resolved(), **params)


def _dockerfile_builder() -> str:
    text = (REPO / "Dockerfile").read_text(encoding="utf-8")
    return text[: text.index("AS runtime")]


def test_image_requirements_include_mcp_sdk_and_sidecar():
    builder = _dockerfile_builder()
    assert re.search(r"^COPY mimer-mcp-sidecar/ \./mimer-mcp-sidecar/$", builder, re.M)
    assert re.search(
        r"pip install --no-cache-dir -r mimer-mcp-sidecar/requirements\.txt \./mimer-mcp-sidecar",
        builder,
    )
    lock = (REPO / "mimer-mcp-sidecar" / "requirements.txt").read_text(encoding="utf-8")
    assert re.search(r"^mcp==\d", lock, re.M), "the SDK must be pinned by the sidecar lock"
    ignored = {
        line.strip()
        for line in (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert not {"mimer-mcp-sidecar", "mimer-mcp-sidecar/**", "mimer-mcp-sidecar/"} & ignored
    # Core Mimer stays free of the SDK: only the lazy remote entrypoint imports it.
    core = (REPO / "requirements.txt").read_text(encoding="utf-8")
    assert not re.search(r"^mcp==", core, re.M)


def test_remote_overlay_binds_loopback_or_uds_only():
    services = _render()["services"]
    assert set(services) == {*REMOTE_SERVICES, ADMIN_SERVICE}
    for name, service in services.items():
        assert "ports" not in service and "expose" not in service, name
        assert service["restart"] == "no"
        command = " ".join(service.get("command") or [])
        assert "0.0.0.0" not in command and not re.search(r"--host[ =]", command), name
        for volume in service["volumes"]:
            if str(volume.get("target", "")).startswith(CONTAINER_STATE_DIR):
                assert volume["source"].startswith(STATE + "/")
                assert volume["bind"] == {"create_host_path": False}
                if name != ADMIN_SERVICE and volume["target"].endswith(("/grant", "/credential")):
                    assert volume["read_only"] is True, (name, volume)

    ingress = services["remote-ingress"]
    # The ingress listens on its Unix socket only and inherits the API environment exactly.
    script = ingress["command"][-1]
    assert f"app.api.remote_ingress --uds {CONTAINER_STATE_DIR}/run/ingress.sock" in script
    assert "--port" not in script and "network_mode" not in ingress
    api = _resolved()["services"]["api"]
    for key in ("image", "user", "environment", "secrets", "networks", "working_dir"):
        assert ingress[key] == api[key], key
    for key in ("build", "healthcheck", "depends_on"):
        assert key not in ingress
    assert all(volume in ingress["volumes"] for volume in api["volumes"])

    for name in ("remote-mcp", "remote-consent"):
        service = services[name]
        # Host network so the process' 127.0.0.1 listener (enforced in code) is the host
        # loopback that Tailscale maps; nothing else of the API environment is inherited.
        assert service["network_mode"] == "host"
        assert service["image"] == IMAGE and service["user"] == api["user"]
        assert "secrets" not in service and set(service["environment"]) == {
            "PYTHONUNBUFFERED",
            "PYTHONDONTWRITEBYTECODE",
        }
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert service["read_only"] is True
        assert "--port" in service["command"]
        assert not any(v.get("target") == "/srv/vault" for v in service["volumes"])
    assert "--credential-file" in services["remote-mcp"]["command"]
    assert not any(
        v["target"].endswith("/credential") for v in services["remote-consent"]["volumes"]
    )


def test_ingress_runs_the_instance_state_preflight_before_serving():
    script = _render()["services"]["remote-ingress"]["command"][-1]
    preflight = script.index("python -m app.instance.runtime preflight")
    serve = script.index("exec python -m app.api.remote_ingress")
    assert preflight < serve and "&&" in script[preflight:serve]
    assert '--channel "$$PKM_ENVIRONMENT"' in script and "--consumer api" in script


def test_admin_service_is_the_only_writer_and_logs_nothing():
    admin = _render()["services"][ADMIN_SERVICE]
    assert admin["profiles"] == ["remote-admin"]
    assert admin["network_mode"] == "none"
    assert admin["logging"] == {"driver": "none"}
    writable = {v["target"] for v in admin["volumes"] if v["read_only"] is False}
    assert writable == {
        f"{CONTAINER_STATE_DIR}/{name}" for name in ("grant", "credential", "oauth")
    }
    assert admin["cap_drop"] == ["ALL"] and admin["read_only"] is True


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda api: api.update(user="0:0"), "non-root"),
        (lambda api: api.pop("user"), "non-root"),
        (lambda api: api.update(user="root"), "non-root"),
        (lambda api: api.update(image="ghcr.io/example/pkm-app:dev-local"), "digest"),
        (lambda api: api["environment"].pop("PKM_ENVIRONMENT"), "PKM_ENVIRONMENT"),
    ],
)
def test_overlay_refuses_root_unpinned_or_unbound_api(change, message):
    resolved = _resolved()
    change(resolved["services"]["api"])
    with pytest.raises(OverlayError, match=message):
        _render(resolved)


def test_overlay_refuses_a_config_that_is_not_the_running_api():
    with pytest.raises(OverlayError, match="running api image"):
        _render(expect_image="ghcr.io/example/pkm-app:other@sha256:" + "b" * 64)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"state_dir": "relative/dir"}, "absolute"),
        ({"state_dir": "/srv/../etc"}, "absolute"),
        ({"public_port": 80}, "unprivileged"),
        ({"public_port": 18471, "consent_port": 18471}, "separate ports"),
    ],
)
def test_overlay_refuses_unsafe_parameters(kwargs, message):
    with pytest.raises(OverlayError, match=message):
        _render(**kwargs)


def test_overlay_refuses_a_stack_without_api_or_with_remote_services():
    with pytest.raises(OverlayError, match="no api service"):
        _render({"services": {}})
    resolved = _resolved()
    resolved["services"]["remote-mcp"] = {"image": "x"}
    with pytest.raises(OverlayError, match="already defines"):
        _render(resolved)


def test_default_stack_has_no_remote_service():
    composes = sorted(REPO.glob("docker-compose*.y*ml"))
    assert composes
    for compose in composes:
        text = compose.read_text(encoding="utf-8")
        # Compose files use !override/!reset tags, so match top-level service keys textually.
        assert not re.search(r"^  remote-[\w-]+:\s*$", text, re.M), compose.name
        assert "app.remote_mcp" not in text and "remote_ingress" not in text, compose.name


def test_overlay_cli_writes_owner_only_file_and_no_secret_to_stdout(tmp_path, capsys, monkeypatch):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_resolved())))
    out = tmp_path / "state" / "remote.json"
    argv = ["--state-dir", STATE, "--public-port", "18471", "--consent-port", "18472"]
    argv += ["--expect-image", IMAGE, "--out", str(out)]
    assert compose_overlay.main(argv) == 0
    printed = capsys.readouterr().out
    # The file carries the API's resolved environment (secrets included): owner-only, and
    # never echoed.
    assert FAKE_SECRET not in printed
    assert out.stat().st_mode & 0o077 == 0
    assert FAKE_SECRET in out.read_text(encoding="utf-8")
    assert set(json.loads(out.read_text(encoding="utf-8"))["services"]) == {
        *REMOTE_SERVICES,
        ADMIN_SERVICE,
    }


def test_grant_cli_writes_credential_to_owner_only_file_and_revokes(tmp_path, capsys):
    from app.remote_mcp.grant import load_grant, main as grant_main

    grant_dir = tmp_path / "grant"
    credential = tmp_path / "credential" / "remote-credential"
    credential.parent.mkdir()
    grant_path = grant_dir / "remote-grant.json"
    argv = ["issue", "--path", str(grant_path), "--vault-binding-id", "binding-a"]
    argv += ["--tool", "mimer.capture", "--days", "1", "--credential-out", str(credential)]
    assert grant_main(argv) == 0
    printed = capsys.readouterr().out
    secret = credential.read_text(encoding="utf-8").strip()
    assert secret and secret not in printed
    assert credential.stat().st_mode & 0o077 == 0
    # An existing credential file is never overwritten.
    assert grant_main(argv) == 2
    assert credential.read_text(encoding="utf-8").strip() == secret
    # The authoritative kill works on the admin service's writable grant mount.
    assert grant_main(["revoke", "--path", str(grant_path)]) == 0
    assert load_grant(grant_path).active is False


def test_channel_deploy_retires_remote_services_first():
    script = (REPO / "scripts" / "deploy_channel.sh").read_text(encoding="utf-8")
    body = script[script.index("recreate_channel_services() {") :]
    body = body[: body.index("\n}\n")]
    first = body.index("retire_remote_mcp_services || return $?")
    assert first < body.index("compose stop") and first < body.index("compose up")
    retire = script[script.index("retire_remote_mcp_services() {") :]
    for service in (*REMOTE_SERVICES, ADMIN_SERVICE):
        assert service in retire[: retire.index("\n}\n")]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")
def test_overlay_validates_with_docker_compose(tmp_path):
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")
    resolved = _resolved()
    (tmp_path / "pg").write_text("x", encoding="utf-8")
    resolved["secrets"]["postgres_password"]["file"] = str(tmp_path / "pg")
    base = tmp_path / "resolved.json"
    base.write_text(json.dumps(resolved), encoding="utf-8")
    overlay = tmp_path / "remote.json"
    overlay.write_text(json.dumps(_render(resolved)), encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "-f", str(base), "-f", str(overlay), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
