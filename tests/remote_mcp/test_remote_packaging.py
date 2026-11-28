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
    CONTAINER_STATE_DIR,
    REMOTE_SERVICES,
    OverlayError,
    render_overlay,
)

REPO = Path(__file__).resolve().parents[2]
STATE = "/srv/example-channel/remote-mcp"


def _resolved() -> dict:
    """A trimmed `docker compose config --format json` of a channel stack."""

    return {
        "name": "pkm-example",
        "services": {
            "db": {"image": "pgvector/pgvector:pg16"},
            "api": {
                "image": "ghcr.io/example/pkm-app:0123456789abcdef",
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


def _render() -> dict:
    return render_overlay(_resolved(), state_dir=STATE, public_port=18471, consent_port=18472)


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
    assert set(services) == set(REMOTE_SERVICES)
    for name, service in services.items():
        assert "ports" not in service and "expose" not in service, name
        assert service["restart"] == "no"
        joined = " ".join(service["command"])
        assert "0.0.0.0" not in joined and "--host" not in joined, name
        for volume in service["volumes"]:
            if str(volume.get("target", "")).startswith(CONTAINER_STATE_DIR):
                assert volume["source"].startswith(STATE + "/")
                assert volume["bind"] == {"create_host_path": False}
                if volume["target"].endswith(("/grant", "/credential")):
                    assert volume["read_only"] is True, (name, volume)

    ingress = services["remote-ingress"]
    # The ingress listens on its Unix socket only and inherits the API environment exactly.
    assert ingress["command"][:5] == [
        "python",
        "-m",
        "app.api.remote_ingress",
        "--uds",
        f"{CONTAINER_STATE_DIR}/run/ingress.sock",
    ]
    assert "--port" not in ingress["command"]
    assert "network_mode" not in ingress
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
        assert service["image"] == api["image"] and service["user"] == api["user"]
        assert "secrets" not in service and "DATABASE_PASSWORD_FILE" not in service["environment"]
        assert "--port" in service["command"]
        assert not any(v.get("target") == "/srv/vault" for v in service["volumes"])
    assert "--credential-file" in services["remote-mcp"]["command"]
    assert not any(
        v["target"].endswith("/credential") for v in services["remote-consent"]["volumes"]
    )
    # Nothing secret is carried in the rendered file itself.
    rendered = json.dumps(_render())
    assert "secret" not in rendered.replace("secrets", "").lower()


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
    params = {"state_dir": STATE, "public_port": 18471, "consent_port": 18472, **kwargs}
    with pytest.raises(OverlayError, match=message):
        render_overlay(_resolved(), **params)


def test_overlay_refuses_a_stack_without_api_or_with_remote_services():
    with pytest.raises(OverlayError, match="no api service"):
        render_overlay({"services": {}}, state_dir=STATE, public_port=18471, consent_port=18472)
    resolved = _resolved()
    resolved["services"]["remote-mcp"] = {"image": "x"}
    with pytest.raises(OverlayError, match="already defines"):
        render_overlay(resolved, state_dir=STATE, public_port=18471, consent_port=18472)


def test_default_stack_has_no_remote_service():
    composes = sorted(REPO.glob("docker-compose*.y*ml"))
    assert composes
    for compose in composes:
        text = compose.read_text(encoding="utf-8")
        # Compose files use !override/!reset tags, so match top-level service keys textually.
        assert not re.search(r"^  remote-[\w-]+:\s*$", text, re.M), compose.name
        assert "app.remote_mcp" not in text and "remote_ingress" not in text, compose.name


def test_overlay_cli_writes_json(tmp_path, capsys):
    resolved = tmp_path / "resolved.json"
    resolved.write_text(json.dumps(_resolved()), encoding="utf-8")
    assert (
        compose_overlay.main(
            [
                str(resolved),
                "--state-dir",
                STATE,
                "--public-port",
                "18471",
                "--consent-port",
                "18472",
            ]
        )
        == 0
    )
    assert set(json.loads(capsys.readouterr().out)["services"]) == set(REMOTE_SERVICES)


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
    overlay.write_text(
        json.dumps(
            render_overlay(resolved, state_dir=STATE, public_port=18471, consent_port=18472)
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["docker", "compose", "-f", str(base), "-f", str(overlay), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
