"""Render the opt-in ADR-0070 remote MCP services for one channel stack (#6692).

The remote ingress wraps the runtime app, so it must run with exactly the API's image, user,
vault, database and secret environment. That configuration differs per channel and is spread
over several compose files, so it is not copied by hand: this renderer takes the channel's
*resolved* configuration (``docker compose ... config --format json``) and derives three
services from its ``api`` service:

* ``remote-ingress``: the API environment, serving only a Unix socket in a host directory that
  only the remote entrypoint shares. No TCP listener, no published port.
* ``remote-mcp``: the public entrypoint (the Funnel backend). Host network so its loopback
  listener is the host's loopback; no published port, no LAN bind.
* ``remote-consent``: the tailnet-only authorization and consent surface (the Serve backend),
  also on the host loopback.

Nothing here turns anything on. The output is a separate compose file the operator includes
explicitly; the default channel stack is unchanged. Funnel and Serve stay operator steps.

Secrets are never in the output: the grant, the remote credential and the OAuth config and
store are owner-only files under one host state directory, mounted at a fixed container path
(``CONTAINER_STATE_DIR``). The OAuth config written by ``oauth provision`` must use these
container paths.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import PurePosixPath
from typing import Any, Mapping, Sequence

#: Fixed container path of the remote MCP state directory in all three services.
CONTAINER_STATE_DIR = "/app/remote-mcp"
INGRESS_SOCKET = f"{CONTAINER_STATE_DIR}/run/ingress.sock"
GRANT_PATH = f"{CONTAINER_STATE_DIR}/grant/remote-grant.json"
CREDENTIAL_PATH = f"{CONTAINER_STATE_DIR}/credential/remote-credential"
OAUTH_CONFIG_PATH = f"{CONTAINER_STATE_DIR}/oauth/oauth.json"
OAUTH_STORE_PATH = f"{CONTAINER_STATE_DIR}/oauth/oauth.sqlite3"
REMOTE_SERVICES = ("remote-ingress", "remote-mcp", "remote-consent")

#: API service keys that do not carry over: listeners, health probes bound to the API port,
#: build inputs, identity of the API container, and start ordering (the remote services are
#: started with ``--no-deps`` after the stack is healthy).
_DROPPED_API_KEYS = (
    "build",
    "ports",
    "expose",
    "healthcheck",
    "container_name",
    "hostname",
    "depends_on",
    "labels",
    "command",
    "entrypoint",
    "deploy",
    "profiles",
)


class OverlayError(ValueError):
    """The resolved configuration cannot carry the remote profile."""


def _bind(source: str, target: str, *, read_only: bool) -> dict[str, Any]:
    return {
        "type": "bind",
        "source": source,
        "target": target,
        "read_only": read_only,
        # A missing state directory must fail closed, never become a fresh empty directory.
        "bind": {"create_host_path": False},
    }


def _port(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1024 <= value <= 65535:
        raise OverlayError(f"{name} must be an unprivileged TCP port")
    return value


def render_overlay(
    resolved: Mapping[str, Any],
    *,
    state_dir: str,
    public_port: int,
    consent_port: int,
) -> dict[str, Any]:
    """Return the compose overlay with the three remote services derived from ``api``."""

    host_state = PurePosixPath(state_dir)
    if not host_state.is_absolute() or ".." in host_state.parts:
        raise OverlayError("state_dir must be an absolute host path")
    if _port(public_port, "public_port") == _port(consent_port, "consent_port"):
        raise OverlayError("the public and consent listeners need separate ports")
    services = resolved.get("services")
    if not isinstance(services, Mapping) or not isinstance(services.get("api"), Mapping):
        raise OverlayError("the resolved configuration has no api service")
    clash = sorted(set(REMOTE_SERVICES) & set(services))
    if clash:
        raise OverlayError(f"the resolved configuration already defines {clash}")
    api = services["api"]
    image = api.get("image")
    if not isinstance(image, str) or not image:
        raise OverlayError("the api service has no pinned image")
    user = api.get("user")

    def path(*parts: str) -> str:
        return str(host_state.joinpath(*parts))

    grant = _bind(path("grant"), f"{CONTAINER_STATE_DIR}/grant", read_only=True)
    run = _bind(path("run"), f"{CONTAINER_STATE_DIR}/run", read_only=False)

    ingress = {
        key: copy.deepcopy(value) for key, value in api.items() if key not in _DROPPED_API_KEYS
    }
    ingress["volumes"] = [*copy.deepcopy(api.get("volumes") or []), grant, run]
    ingress["restart"] = "no"
    ingress["command"] = [
        "python",
        "-m",
        "app.api.remote_ingress",
        "--uds",
        INGRESS_SOCKET,
        "--grant-path",
        GRANT_PATH,
    ]
    # The socket is the only listener; a network is not needed for it but keeps the database
    # reachable exactly as the API reaches it.

    def light(command: list[str], volumes: list[dict[str, Any]]) -> dict[str, Any]:
        service: dict[str, Any] = {
            "image": image,
            "restart": "no",
            # Host network: the process binds 127.0.0.1 (enforced in code), which is then the
            # host loopback that Tailscale Serve/Funnel map. No published port, no LAN bind.
            "network_mode": "host",
            "working_dir": "/app",
            "environment": {"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            "volumes": volumes,
            "command": command,
        }
        if user is not None:
            service["user"] = user
        if "logging" in api:
            service["logging"] = copy.deepcopy(api["logging"])
        return service

    oauth = _bind(path("oauth"), f"{CONTAINER_STATE_DIR}/oauth", read_only=False)
    credential = _bind(path("credential"), f"{CONTAINER_STATE_DIR}/credential", read_only=True)
    public = light(
        [
            "python",
            "-m",
            "app.remote_mcp.entrypoint",
            "--oauth-config",
            OAUTH_CONFIG_PATH,
            "--ingress-uds",
            INGRESS_SOCKET,
            "--credential-file",
            CREDENTIAL_PATH,
            "--port",
            str(public_port),
        ],
        [copy.deepcopy(oauth), copy.deepcopy(grant), credential, copy.deepcopy(run)],
    )
    consent = light(
        [
            "python",
            "-m",
            "app.remote_mcp.oauth_http",
            "--surface",
            "tailnet",
            "--port",
            str(consent_port),
            "--config",
            OAUTH_CONFIG_PATH,
        ],
        [copy.deepcopy(oauth), copy.deepcopy(grant)],
    )
    overlay: dict[str, Any] = {
        "services": {
            "remote-ingress": ingress,
            "remote-mcp": public,
            "remote-consent": consent,
        }
    }
    if "name" in resolved:
        overlay["name"] = resolved["name"]
    return overlay


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.remote_mcp.compose_overlay",
        description="Render the opt-in remote MCP services from a resolved channel config.",
    )
    parser.add_argument("resolved", help="`docker compose ... config --format json` output, or -")
    parser.add_argument("--state-dir", required=True, help="absolute owner-only host directory")
    parser.add_argument("--public-port", type=int, required=True)
    parser.add_argument("--consent-port", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.resolved == "-":
            resolved = json.load(sys.stdin)
        else:
            with open(args.resolved, encoding="utf-8") as handle:
                resolved = json.load(handle)
        overlay = render_overlay(
            resolved,
            state_dir=args.state_dir,
            public_port=args.public_port,
            consent_port=args.consent_port,
        )
    except (OSError, ValueError) as exc:
        parser.error(f"refused: {exc}")
    # ensure_ascii=False: compose's parser rejects \\u escapes in some paths.
    json.dump(overlay, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
