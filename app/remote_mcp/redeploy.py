"""Carry the running remote MCP services across one channel deploy (#6823).

The ADR-0070 remote services run ``python -m app.*`` processes, so the deploy's host-wide writer
census counts them, but they live in a separately rendered overlay that the instance-state fence
never stops. ``scripts/deploy_channel.sh`` therefore records which of them are *running* before
it touches anything (``capture``), removes them with the other writers, and afterwards
(``restore``) re-renders the overlay from the new running API and starts exactly those services
again, ingress first. A channel where none was running is left alone: nothing here enables the
profile, and no grant, OAuth, credential, identity, Funnel or Serve state is read or changed.

The plan file names only the overlay path, the state directory, the two ports and the service
names. The overlay itself holds the API's secrets and is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Sequence

from app.remote_mcp.compose_overlay import (
    CONTAINER_STATE_DIR,
    REMOTE_SERVICES,
    OverlayError,
    render_overlay,
    write_private,
)

PLAN_SCHEMA = "agentic-pkm.remote-mcp-redeploy.v1"
_CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
_PROJECT_LABEL = "com.docker.compose.project"
_SERVICE_LABEL = "com.docker.compose.service"
_SOCKET_TIMEOUT_SECONDS = 60.0
_RUNNING_TIMEOUT_SECONDS = 60.0

Runner = Callable[..., subprocess.CompletedProcess]


class RedeployError(RuntimeError):
    """The remote services cannot be carried across this deploy."""


def _run(argv: Sequence[str], *, runner: Runner, input_text: str | None = None,
         env: dict[str, str] | None = None) -> str:
    result = runner(list(argv), input=input_text, capture_output=True, text=True, check=False,
                    env=env, timeout=120)
    if result.returncode != 0:
        # The command name only: docker output can echo environment values.
        raise RedeployError(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed".strip())
    return result.stdout


def _port_after_flag(command: object, service: str) -> int:
    if not isinstance(command, list) or command.count("--port") != 1:
        raise RedeployError(f"{service} has no single --port in the overlay")
    raw = command[command.index("--port") + 1] if command.index("--port") + 1 < len(command) else ""
    if not isinstance(raw, str) or not raw.isdigit():
        raise RedeployError(f"{service} port is malformed in the overlay")
    return int(raw)


def _state_dir(overlay: dict[str, Any]) -> str:
    volumes = (overlay.get("services", {}).get("remote-mcp") or {}).get("volumes") or []
    run_target = f"{CONTAINER_STATE_DIR}/run"
    sources = [v.get("source") for v in volumes if isinstance(v, dict) and v.get("target") == run_target]
    if len(sources) != 1 or not isinstance(sources[0], str):
        raise RedeployError("the overlay has no single remote state directory")
    path = PurePosixPath(sources[0])
    if not path.is_absolute() or ".." in path.parts or path.name != "run":
        raise RedeployError("the overlay state directory is not absolute")
    return str(path.parent)


def _running_ids(project: str, service: str, *, runner: Runner) -> list[str]:
    output = _run(
        ["docker", "ps", "-q", "--no-trunc",
         "--filter", f"label={_PROJECT_LABEL}={project}",
         "--filter", f"label={_SERVICE_LABEL}={service}",
         "--filter", "status=running"],
        runner=runner,
    )
    return [line.strip() for line in output.splitlines() if line.strip()]


def capture(project: str, *, runner: Runner | None = None) -> dict[str, Any]:
    """Record the running remote services of ``project`` and how to render them again."""

    runner = runner or subprocess.run
    if not project:
        raise RedeployError("the compose project is empty")
    running: list[str] = []
    container = ""
    for service in REMOTE_SERVICES:
        ids = _running_ids(project, service, runner=runner)
        if len(ids) > 1:
            raise RedeployError(f"more than one running {service}")
        if ids:
            running.append(service)
            container = container or ids[0]
    plan: dict[str, Any] = {"schema": PLAN_SCHEMA, "project": project, "services": running}
    if not running:
        return plan
    inspected = json.loads(_run(["docker", "inspect", container], runner=runner))
    labels = (inspected[0].get("Config") or {}).get("Labels") or {}
    config_files = labels.get(_CONFIG_FILES_LABEL)
    if (not isinstance(config_files, str) or "," in config_files
            or not PurePosixPath(config_files).is_absolute()):
        raise RedeployError("the remote services were not started from one overlay file")
    overlay_path = Path(config_files)
    overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
    services = overlay.get("services") or {}
    plan.update(
        overlay=str(overlay_path),
        state_dir=_state_dir(overlay),
        public_port=_port_after_flag((services.get("remote-mcp") or {}).get("command"), "remote-mcp"),
        consent_port=_port_after_flag(
            (services.get("remote-consent") or {}).get("command"), "remote-consent"),
    )
    return plan


def _load_plan(path: Path) -> dict[str, Any]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    services = plan.get("services")
    if (not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA
            or not isinstance(plan.get("project"), str) or not plan["project"]
            or not isinstance(services, list) or len(set(services)) != len(services)
            or any(service not in REMOTE_SERVICES for service in services)):
        raise RedeployError("the remote MCP plan is malformed")
    if services and not all(
        isinstance(plan.get(key), int) and not isinstance(plan.get(key), bool)
        for key in ("public_port", "consent_port")
    ):
        raise RedeployError("the remote MCP plan is malformed")
    return plan


def _socket_is_fresh(path: Path, since: float) -> bool:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_mtime >= since


def restore(plan_path: Path, *, runner: Runner | None = None,
            clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Start again exactly the services ``capture`` saw running, on the new running API."""

    runner = runner or subprocess.run
    plan = _load_plan(plan_path)
    services: list[str] = plan["services"]
    if not services:
        return []
    project = plan["project"]
    api_ids = _running_ids(project, "api", runner=runner)
    if len(api_ids) != 1:
        raise RedeployError("the channel has no single running api to render from")
    inspected = json.loads(_run(["docker", "inspect", api_ids[0]], runner=runner))
    overlay = render_overlay(
        inspected,
        state_dir=plan["state_dir"],
        public_port=plan["public_port"],
        consent_port=plan["consent_port"],
    )
    if overlay.get("name") != project:
        raise RedeployError("the running api belongs to another compose project")
    overlay_path = Path(plan["overlay"])
    write_private(overlay_path, overlay)
    compose = ["docker", "compose", "-p", project, "-f", str(overlay_path)]
    env = {**os.environ, "COMPOSE_IGNORE_ORPHANS": "1"}
    started = clock()
    if "remote-ingress" in services:
        _run([*compose, "up", "-d", "--no-deps", "remote-ingress"], runner=runner, env=env)
        socket_path = Path(plan["state_dir"]) / "run" / "ingress.sock"
        deadline = started + _SOCKET_TIMEOUT_SECONDS
        while not _socket_is_fresh(socket_path, started - 1):
            if clock() >= deadline:
                raise RedeployError("remote-ingress did not open its socket")
            sleep(1.0)
    rest = [service for service in services if service != "remote-ingress"]
    if rest:
        _run([*compose, "up", "-d", "--no-deps", *rest], runner=runner, env=env)
    deadline = clock() + _RUNNING_TIMEOUT_SECONDS
    for service in services:
        while len(_running_ids(project, service, runner=runner)) != 1:
            if clock() >= deadline:
                raise RedeployError(f"{service} is not running after restore")
            sleep(1.0)
    return services


def _write_plan(path: Path, plan: dict[str, Any]) -> None:
    if not path.is_absolute():
        raise RedeployError("--out must be an absolute path")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".remote-mcp-plan-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(plan, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.remote_mcp.redeploy")
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("capture")
    capture_parser.add_argument("--project", required=True)
    capture_parser.add_argument("--out", type=Path, required=True)
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            plan = capture(args.project)
            _write_plan(args.out, plan)
            print(json.dumps({"captured": plan["services"]}))
        else:
            print(json.dumps({"restored": restore(args.plan)}))
    except (OSError, ValueError, KeyError, IndexError, TypeError, RedeployError, OverlayError,
            subprocess.SubprocessError) as exc:
        # Type and a fixed message only; never docker output or overlay content.
        message = str(exc) if isinstance(exc, (RedeployError, OverlayError)) else ""
        print(f"remote MCP {args.command} refused: {type(exc).__name__}"
              + (f": {message}" if message else ""), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
