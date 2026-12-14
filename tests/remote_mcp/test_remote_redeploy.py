"""The deploy carries exactly the running remote MCP services across itself (#6823)."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from app.remote_mcp import redeploy
from app.remote_mcp.compose_overlay import render_overlay

PROJECT = "pkm-example"
IMAGE = "ghcr.io/example/pkm-app:0123456789abcdef@sha256:" + "b" * 64


def _api_inspect() -> list:
    return [{
        "State": {"Running": True},
        "Config": {
            "Image": IMAGE,
            "User": "1000:1000",
            "WorkingDir": "/app",
            "Labels": {"com.docker.compose.project": PROJECT, "com.docker.compose.service": "api"},
            "Env": ["PKM_ENVIRONMENT=dev", "DECLARED_BUT_UNSET"],
        },
        "HostConfig": {"NetworkMode": f"{PROJECT}_default"},
        "NetworkSettings": {"Networks": {f"{PROJECT}_default": {}}},
        "Mounts": [],
    }]


class FakeDocker:
    """Records docker calls; `running` maps service -> container id."""

    def __init__(self, running: dict[str, str], overlay: Path | None = None,
                 socket_path: Path | None = None) -> None:
        self.running = dict(running)
        self.overlay = overlay
        self.socket_path = socket_path
        self.calls: list[list[str]] = []
        self._socket: socket.socket | None = None

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        out = ""
        if argv[:2] == ["docker", "ps"]:
            service = next(a.split("=", 2)[2] for a in argv if a.startswith("label=com.docker.compose.service="))
            out = self.running.get(service, "") + "\n"
        elif argv[:2] == ["docker", "inspect"]:
            if argv[2] == "api-id":
                out = json.dumps(_api_inspect())
            else:
                out = json.dumps([{"Config": {"Labels": {
                    "com.docker.compose.project.config_files": str(self.overlay)}}}])
        elif argv[:2] == ["docker", "compose"]:
            assert kwargs["env"]["COMPOSE_IGNORE_ORPHANS"] == "1"
            services = argv[argv.index("--no-deps") + 1:]
            for service in services:
                self.running[service] = f"{service}-new"
            if "remote-ingress" in services and self.socket_path is not None:
                self.socket_path.unlink(missing_ok=True)
                self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._socket.bind(str(self.socket_path))
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def short_tmp():
    # The platform Unix-socket address limit needs a short private path.
    path = Path(tempfile.mkdtemp(prefix="rm6823-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _state(root: Path) -> Path:
    state = Path(root) / "s"
    for name in ("grant", "credential", "oauth", "run"):
        (state / name).mkdir(parents=True)
    return state


def _overlay(state: Path) -> Path:
    path = state / "remote-overlay.json"
    path.write_text(json.dumps(render_overlay(
        _api_inspect(), state_dir=str(state), public_port=18441, consent_port=18442)))
    return path


def test_capture_without_running_services_is_noop(tmp_path):
    docker = FakeDocker({"api": "api-id"})
    plan = redeploy.capture(PROJECT, runner=docker)
    assert plan == {"schema": redeploy.PLAN_SCHEMA, "project": PROJECT, "services": []}
    assert all(call[:2] == ["docker", "ps"] for call in docker.calls)
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan))
    assert redeploy.restore(plan_path, runner=docker) == []
    # Nothing is rendered or started in a channel where MCP was not running.
    assert all(call[:2] == ["docker", "ps"] for call in docker.calls)


def test_capture_reads_overlay_without_its_secrets(tmp_path):
    state = _state(tmp_path)
    overlay = _overlay(state)
    docker = FakeDocker({"remote-mcp": "mcp-id", "remote-ingress": "ing-id"}, overlay)
    plan = redeploy.capture(PROJECT, runner=docker)
    assert plan["services"] == ["remote-ingress", "remote-mcp"]
    assert plan["overlay"] == str(overlay)
    assert plan["state_dir"] == str(state)
    assert (plan["public_port"], plan["consent_port"]) == (18441, 18442)
    assert set(plan) == {"schema", "project", "services", "overlay", "state_dir",
                         "public_port", "consent_port"}


def test_restore_starts_only_captured_services(tmp_path, short_tmp):
    state = _state(short_tmp)
    overlay = _overlay(state)
    (state / "run" / "ingress.sock").write_text("stale")
    before = {"remote-ingress": "ing-id", "remote-mcp": "mcp-id", "api": "api-id"}
    docker = FakeDocker(before, overlay)
    plan = redeploy.capture(PROJECT, runner=docker)
    assert plan["services"] == ["remote-ingress", "remote-mcp"]
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan))
    overlay.write_text("{}")  # the deploy removed the services; the file is re-rendered

    docker = FakeDocker({"api": "api-id"}, overlay, state / "run" / "ingress.sock")
    assert redeploy.restore(plan_path, runner=docker, sleep=lambda _s: None) == [
        "remote-ingress", "remote-mcp"]
    ups = [call for call in docker.calls if call[:2] == ["docker", "compose"]]
    assert [call[call.index("--no-deps") + 1:] for call in ups] == [["remote-ingress"], ["remote-mcp"]]
    assert "remote-consent" not in docker.running
    rendered = json.loads(overlay.read_text())
    assert rendered["services"]["remote-mcp"]["image"] == IMAGE
    assert overlay.stat().st_mode & 0o077 == 0


def test_restore_refuses_a_stale_ingress_socket(tmp_path, short_tmp):
    state = _state(short_tmp)
    overlay = _overlay(state)
    sock = state / "run" / "ingress.sock"
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(redeploy.capture(
        PROJECT, runner=FakeDocker({"remote-ingress": "ing-id"}, overlay))))
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock))
    # The restore starts after the stale socket was made.
    start = int(time.time()) + 5
    ticks = iter(range(start, start + 200))
    docker = FakeDocker({"api": "api-id"}, overlay)  # compose up never opens a new socket
    with pytest.raises(redeploy.RedeployError, match="did not open its socket"):
        redeploy.restore(plan_path, runner=docker, clock=lambda: float(next(ticks)),
                         sleep=lambda _s: None)
    stale.close()


@pytest.mark.parametrize("plan", [
    {"schema": "other", "project": PROJECT, "services": []},
    {"schema": redeploy.PLAN_SCHEMA, "project": PROJECT, "services": ["remote-admin"]},
    {"schema": redeploy.PLAN_SCHEMA, "project": "", "services": []},
    {"schema": redeploy.PLAN_SCHEMA, "project": PROJECT, "services": ["remote-mcp"]},
])
def test_restore_refuses_malformed_plan(tmp_path, plan):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan))
    with pytest.raises(redeploy.RedeployError):
        redeploy.restore(plan_path, runner=FakeDocker({}))


def test_cli_errors_carry_no_docker_output(tmp_path, capsys, monkeypatch):
    def failing(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "secret-canary", "secret-canary")

    monkeypatch.setattr(redeploy.subprocess, "run", failing)
    assert redeploy.main(["capture", "--project", PROJECT, "--out", str(tmp_path / "p.json")]) == 1
    captured = capsys.readouterr()
    assert "secret-canary" not in captured.out + captured.err
    assert "remote MCP capture refused" in captured.err
