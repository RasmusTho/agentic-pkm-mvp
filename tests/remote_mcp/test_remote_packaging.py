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
FAKE_SECRET = "host-layer-value-for-tests-only"


def _inspect() -> list:
    """A trimmed `docker inspect <project>-api-1` of a running channel API."""

    return [
        {
            "State": {"Running": True},
            "Config": {
                "Image": IMAGE,
                "User": "1000:1000",
                "WorkingDir": "/app",
                "Labels": {
                    "com.docker.compose.project": "pkm-example",
                    "com.docker.compose.service": "api",
                },
                "Env": [
                    "DATABASE_PASSWORD_FILE=/run/secrets/postgres_password",
                    "VAULT_ROOT=/srv/vault",
                    "PKM_ENVIRONMENT=dev",
                    # What the deploy wrapper's host-secret env layer delivers.
                    f"GITHUB_TOKEN={FAKE_SECRET}",
                    "PRICE=$5",
                ],
            },
            "HostConfig": {
                "NetworkMode": "pkm-example_default",
                "LogConfig": {"Type": "json-file", "Config": {"max-size": "50m"}},
            },
            "NetworkSettings": {"Networks": {"pkm-example_default": {}}},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "pkm-example_instance-state",
                    "Source": "/var/lib/docker/volumes/pkm-example_instance-state/_data",
                    "Destination": "/app/instance-state",
                    "RW": True,
                },
                {"Type": "bind", "Source": "/srv/vault", "Destination": "/srv/vault", "RW": True},
                {
                    "Type": "bind",
                    "Source": "/run/example/postgres/password",
                    "Destination": "/run/secrets/postgres_password",
                    "RW": False,
                },
            ],
        }
    ]


def _api(inspected: list | None = None) -> dict:
    return (inspected or _inspect())[0]


def _render(inspected: list | None = None, **overrides) -> dict:
    params = {"state_dir": STATE, "public_port": 18471, "consent_port": 18472, **overrides}
    return render_overlay(inspected if inspected is not None else _inspect(), **params)


def _dockerfile_builder() -> str:
    text = (REPO / "Dockerfile").read_text(encoding="utf-8")
    return text[: text.index("AS runtime")]


def test_image_requirements_include_mcp_sdk_and_sidecar():
    builder = _dockerfile_builder()
    assert re.search(r"^COPY mimer-mcp-sidecar/ \./mimer-mcp-sidecar/$", builder, re.M)
    assert "pip install --no-cache-dir --requirement mimer-mcp-sidecar/requirements.txt" in builder
    assert "pip install --no-cache-dir --no-deps ./mimer-mcp-sidecar" in builder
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
    api = _api()
    assert ingress["image"] == IMAGE and ingress["user"] == "1000:1000"
    assert ingress["networks"] == {"pkm-example_default": {}}
    assert ingress["environment"]["PKM_ENVIRONMENT"] == "dev"
    # Values are literal: a `$` in the API environment is never re-interpolated by compose.
    assert ingress["environment"]["PRICE"] == "$$5"
    targets = {volume["target"]: volume for volume in ingress["volumes"]}
    for mount in api["Mounts"]:
        assert targets[mount["Destination"]]["read_only"] is (mount["RW"] is False)
    assert targets["/app/instance-state"]["source"] == "pkm-example_instance-state"
    for key in ("ports", "depends_on", "build"):
        assert key not in ingress
    # Not the API's copied probe: its own socket (#7001).
    assert ingress["healthcheck"]["test"][-1].endswith("/run/ingress.sock")

    for name in ("remote-mcp", "remote-consent"):
        service = services[name]
        # Host network so the process' 127.0.0.1 listener (enforced in code) is the host
        # loopback that Tailscale maps; nothing else of the API environment is inherited.
        assert service["network_mode"] == "host"
        assert service["image"] == IMAGE and service["user"] == "1000:1000"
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


def _without_user(api):
    api["Config"].pop("User")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda api: api["Config"].update(User="0:0"), "non-root"),
        (_without_user, "non-root"),
        (lambda api: api["Config"].update(User="root"), "non-root"),
        (lambda api: api["Config"].update(Image="ghcr.io/example/pkm-app:dev-local"), "digest"),
        (lambda api: api["Config"].update(Env=["A=1"]), "PKM_ENVIRONMENT"),
        (lambda api: api["State"].update(Running=False), "not running"),
        (
            lambda api: api["Config"]["Labels"].update({"com.docker.compose.service": "worker"}),
            "api service",
        ),
        (lambda api: api["HostConfig"].update(NetworkMode="host"), "compose network"),
        (lambda api: api["Mounts"].append({"Type": "tmpfs", "Destination": "/x"}), "mount type"),
    ],
)
def test_overlay_refuses_root_unpinned_or_foreign_api(change, message):
    inspected = _inspect()
    change(inspected[0])
    with pytest.raises(OverlayError, match=message):
        _render(inspected)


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


def test_overlay_is_self_contained_in_the_api_project():
    overlay = _render()
    assert overlay["name"] == "pkm-example"
    assert overlay["networks"] == {
        "pkm-example_default": {"external": True, "name": "pkm-example_default"}
    }
    assert overlay["volumes"] == {
        "pkm-example_instance-state": {"external": True, "name": "pkm-example_instance-state"}
    }
    with pytest.raises(OverlayError, match="exactly one"):
        _render([*_inspect(), *_inspect()])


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

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_inspect())))
    out = tmp_path / "state" / "remote.json"
    argv = ["--state-dir", STATE, "--public-port", "18471", "--consent-port", "18472"]
    argv += ["--out", str(out)]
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


def test_overlay_drops_key_only_environment():
    inspected = _inspect()
    inspected[0]["Config"]["Env"].append("DECLARED_BUT_UNSET")
    environment = _render(inspected)["services"]["remote-ingress"]["environment"]
    assert "DECLARED_BUT_UNSET" not in environment
    assert environment["PKM_ENVIRONMENT"] == "dev"
    for malformed in ("", "=value"):
        broken = _inspect()
        broken[0]["Config"]["Env"].append(malformed)
        with pytest.raises(OverlayError, match="malformed container environment"):
            _render(broken)


def test_channel_deploy_retires_remote_services_first():
    script = (REPO / "scripts" / "deploy_channel.sh").read_text(encoding="utf-8")
    # #6823: the writer census in the instance-state fence counts the remote processes, so
    # they are captured before any mutation, retired before the fence and restored (only
    # where they were running) before the receipt.
    capture = script.index("capture_remote_mcp_services || exit $?")
    assert capture < script.index("DEPLOY_FAILURE_STAGE=pin_write")
    prepare = script.index("DEPLOY_FAILURE_STAGE=instance_prepare")
    fence = script.index("prepare_instance_state_deployment compose", prepare)
    assert prepare < script.index("retire_remote_mcp_services || exit $?", prepare) < fence
    stage = script.index("DEPLOY_FAILURE_STAGE=remote_mcp_restore")
    restore = script.index("\nrestore_remote_mcp_services_after_deploy\n", stage)
    assert restore < script.index("DEPLOY_FAILURE_STAGE=receipt")
    # A failed restore never rolls the good app deploy back: it is a recorded notice.
    helper = script[script.index("restore_remote_mcp_services_after_deploy() {"):]
    helper = helper[: helper.index("\n}\n")]
    assert "DEPLOY_NOTICE=remote_mcp_restore_failed" in helper and "return 0" in helper
    assert "run_postmutation_gate" not in script[stage:restore + 60]
    assert 'payload["remote_mcp_restore"]' in script
    body = script[script.index("recreate_channel_services() {") :]
    body = body[: body.index("\n}\n")]
    first = body.index("retire_remote_mcp_services || return $?")
    assert first < body.index("compose stop") and first < body.index("compose up")
    # Every place that drains the runtime writers (migration, native source bootstrap, the
    # scalar-rollback switch) drains the remote ingress first.
    stop = "compose stop api worker watcher heimdal-capture-watch companion-ui"
    sites = [match.start() for match in re.finditer(re.escape(stop), script)]
    assert len(sites) >= 3
    for site in sites:
        before = script[max(0, script.rfind("\n}\n", 0, site)) : site]
        assert "retire_remote_mcp_services" in before, script[site - 200 : site]
    retire = script[script.index("retire_remote_mcp_services() {") :]
    for service in (*REMOTE_SERVICES, ADMIN_SERVICE):
        assert service in retire[: retire.index("\n}\n")]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")
def test_overlay_validates_with_docker_compose(tmp_path):
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")
    overlay = tmp_path / "remote.json"
    overlay.write_text(json.dumps(_render()), encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "-f", str(overlay), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_remote_services_probe_their_own_listener():
    """#7001: no service may inherit the image's API probe of :8000/readyz."""
    import socket
    import subprocess
    import sys

    from app.remote_mcp.compose_overlay import INGRESS_SOCKET

    services = _render()["services"]
    expected = {"remote-ingress": INGRESS_SOCKET, "remote-mcp": "18471", "remote-consent": "18472"}
    for name, target in expected.items():
        test = services[name]["healthcheck"]["test"]
        assert test[:3] == ["CMD", "python", "-c"] and test[-1] == target, name
        assert "8000" not in " ".join(test) and "readyz" not in " ".join(test)

    # The probes really pass against a live listener and fail without one.
    probe = services["remote-mcp"]["healthcheck"]["test"][3]
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = str(server.getsockname()[1])
        assert subprocess.run([sys.executable, "-c", probe, port], check=False).returncode == 0
    assert subprocess.run([sys.executable, "-c", probe, port], check=False,
                          stderr=subprocess.DEVNULL).returncode != 0
    uds_probe = services["remote-ingress"]["healthcheck"]["test"][3]
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as short:  # AF_UNIX paths are short on macOS
        path = f"{short}/s.sock"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen()
            assert subprocess.run([sys.executable, "-c", uds_probe, path], check=False).returncode == 0
