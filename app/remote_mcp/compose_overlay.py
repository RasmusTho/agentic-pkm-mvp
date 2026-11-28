"""Render the opt-in ADR-0070 remote MCP services for one channel stack (#6692).

The remote ingress wraps the runtime app, so it must run with exactly the API's image, user,
vault, database and secret environment. That configuration differs per channel and is spread
over several compose files, so it is not copied by hand: this renderer takes the channel's
*resolved* configuration (``docker compose ... config --format json``) and derives the
services from its ``api`` service:

* ``remote-ingress``: the API environment, serving only a Unix socket in a host directory that
  only the remote entrypoint shares. No TCP listener, no published port.
* ``remote-mcp``: the public entrypoint (the Funnel backend). Host network so its loopback
  listener is the host's loopback; no published port, no LAN bind.
* ``remote-consent``: the tailnet-only authorization and consent surface (the Serve backend),
  also on the host loopback.
* ``remote-admin``: a one-off operator container behind a profile (no network, no log driver),
  the only place the grant, credential and OAuth files are writable.

Nothing here turns anything on. The output is a separate compose file the operator includes
explicitly; the default channel stack is unchanged. Funnel and Serve stay operator steps.

The rendered overlay carries the API's resolved environment, which ``compose config`` inlines
from its env-file layers (host secrets included), so it is read from stdin and written only
owner-only to a file. The remote profile's own secrets (grant, remote credential, OAuth config
and store) are separate owner-only files under one host state directory, mounted at a fixed
container path (``CONTAINER_STATE_DIR``); the OAuth config written by ``oauth provision`` must
use these container paths.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

#: Fixed container path of the remote MCP state directory in all three services.
CONTAINER_STATE_DIR = "/app/remote-mcp"
INGRESS_SOCKET = f"{CONTAINER_STATE_DIR}/run/ingress.sock"
GRANT_PATH = f"{CONTAINER_STATE_DIR}/grant/remote-grant.json"
CREDENTIAL_PATH = f"{CONTAINER_STATE_DIR}/credential/remote-credential"
OAUTH_CONFIG_PATH = f"{CONTAINER_STATE_DIR}/oauth/oauth.json"
OAUTH_STORE_PATH = f"{CONTAINER_STATE_DIR}/oauth/oauth.sqlite3"
REMOTE_SERVICES = ("remote-ingress", "remote-mcp", "remote-consent")
#: The one-off operator service (grant issue/revoke, OAuth provision/revoke), behind a profile.
ADMIN_SERVICE = "remote-admin"
ADMIN_PROFILE = "remote-admin"
#: Least privilege for the processes that need none of the API environment.
_HARDENING: dict[str, Any] = {
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "read_only": True,
    "tmpfs": ["/tmp"],
}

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


def _non_root_user(value: object) -> str:
    """The API's ``uid:gid``; uid 0 is refused (the public process shares the host network)."""

    if not isinstance(value, str) or not value.strip():
        raise OverlayError("the api service has no explicit non-root user")
    uid = value.split(":", 1)[0].strip()
    if not uid.isdigit() or int(uid) == 0:
        raise OverlayError("the api service must run as an explicit non-root numeric uid")
    return value


def render_overlay(
    resolved: Mapping[str, Any],
    *,
    state_dir: str,
    public_port: int,
    consent_port: int,
    expect_image: str,
) -> dict[str, Any]:
    """Return the compose overlay with the remote services derived from ``api``.

    ``expect_image`` is the image the running ``api`` container uses (``docker inspect``): a
    configuration resolved from a shell that lacks the deploy environment resolves a different
    image or user, and is refused rather than rendered.
    """

    host_state = PurePosixPath(state_dir)
    if not host_state.is_absolute() or ".." in host_state.parts:
        raise OverlayError("state_dir must be an absolute host path")
    if _port(public_port, "public_port") == _port(consent_port, "consent_port"):
        raise OverlayError("the public and consent listeners need separate ports")
    services = resolved.get("services")
    if not isinstance(services, Mapping) or not isinstance(services.get("api"), Mapping):
        raise OverlayError("the resolved configuration has no api service")
    clash = sorted(set((*REMOTE_SERVICES, ADMIN_SERVICE)) & set(services))
    if clash:
        raise OverlayError(f"the resolved configuration already defines {clash}")
    api = services["api"]
    image = api.get("image")
    if not isinstance(image, str) or "@sha256:" not in image:
        raise OverlayError("the api service image must be pinned by digest")
    if image != expect_image:
        raise OverlayError("the resolved api image is not the running api image")
    user = _non_root_user(api.get("user"))
    environment = api.get("environment")
    channel = (
        (environment or {}).get("PKM_ENVIRONMENT") if isinstance(environment, Mapping) else None
    )
    if not isinstance(channel, str) or not channel.strip():
        raise OverlayError("the api service has no PKM_ENVIRONMENT channel")

    def path(*parts: str) -> str:
        return str(host_state.joinpath(*parts))

    def mount(name: str, *, read_only: bool) -> dict[str, Any]:
        return _bind(path(name), f"{CONTAINER_STATE_DIR}/{name}", read_only=read_only)

    ingress = {
        key: copy.deepcopy(value) for key, value in api.items() if key not in _DROPPED_API_KEYS
    }
    ingress["volumes"] = [
        *copy.deepcopy(api.get("volumes") or []),
        mount("grant", read_only=True),
        mount("run", read_only=False),
    ]
    ingress["restart"] = "no"
    # The same read-only instance-state preflight the API runs (deployment lease, restart fence,
    # runtime floor) gates the ingress before it serves, so it never writes past a fence. The
    # socket is its only listener; it keeps the API's network to reach the database.
    ingress["command"] = [
        "/bin/sh",
        "-c",
        'python -m app.instance.runtime preflight --channel "$$PKM_ENVIRONMENT"'
        " --instance-state-root /app/instance-state --host-global-root /app/instance-ownership"
        " --consumer api"
        f" && exec python -m app.api.remote_ingress --uds {INGRESS_SOCKET} --grant-path {GRANT_PATH}",
    ]

    def light(command: list[str], volumes: list[dict[str, Any]]) -> dict[str, Any]:
        service: dict[str, Any] = {
            "image": image,
            "user": user,
            "restart": "no",
            # Host network: the process binds 127.0.0.1 (enforced in code), which is then the
            # host loopback that Tailscale Serve/Funnel map. No published port, no LAN bind.
            "network_mode": "host",
            "working_dir": "/app",
            "environment": {"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            "volumes": volumes,
            "command": command,
            **copy.deepcopy(_HARDENING),
        }
        if "logging" in api:
            service["logging"] = copy.deepcopy(api["logging"])
        return service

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
        [
            mount("oauth", read_only=False),
            mount("grant", read_only=True),
            mount("credential", read_only=True),
            mount("run", read_only=False),
        ],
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
        [mount("oauth", read_only=False), mount("grant", read_only=True)],
    )
    # The one-off operator container: the only place the grant, credential and OAuth files are
    # writable. No network, and no log driver, so nothing it prints lands in a container log.
    admin: dict[str, Any] = {
        "image": image,
        "user": user,
        "profiles": [ADMIN_PROFILE],
        "restart": "no",
        "network_mode": "none",
        "working_dir": "/app",
        "environment": {"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"},
        "logging": {"driver": "none"},
        "entrypoint": ["python", "-m"],
        "volumes": [
            mount("grant", read_only=False),
            mount("credential", read_only=False),
            mount("oauth", read_only=False),
        ],
        **copy.deepcopy(_HARDENING),
    }
    overlay: dict[str, Any] = {
        "services": {
            "remote-ingress": ingress,
            "remote-mcp": public,
            "remote-consent": consent,
            ADMIN_SERVICE: admin,
        }
    }
    if "name" in resolved:
        overlay["name"] = resolved["name"]
    return overlay


def write_private(path: Path, overlay: Mapping[str, Any]) -> None:
    """Write the overlay owner-only: it carries the API's resolved environment, secrets included."""

    if not path.is_absolute():
        raise OverlayError("--out must be an absolute path")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".remote-overlay-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # ensure_ascii=False: compose's parser rejects \\u escapes in some paths.
            json.dump(overlay, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.remote_mcp.compose_overlay",
        description=(
            "Render the opt-in remote MCP services from a resolved channel config read on stdin"
            " (`docker compose ... config --format json`). The output holds secrets: it is"
            " written owner-only to --out and never to stdout."
        ),
    )
    parser.add_argument("--state-dir", required=True, help="absolute owner-only host directory")
    parser.add_argument("--public-port", type=int, required=True)
    parser.add_argument("--consent-port", type=int, required=True)
    parser.add_argument("--expect-image", required=True, help="the running api container's image")
    parser.add_argument("--out", type=Path, required=True, help="absolute path, written 0600")
    args = parser.parse_args(argv)
    try:
        resolved = json.load(sys.stdin)
        overlay = render_overlay(
            resolved,
            state_dir=args.state_dir,
            public_port=args.public_port,
            consent_port=args.consent_port,
            expect_image=args.expect_image,
        )
        write_private(args.out, overlay)
    except (OSError, ValueError) as exc:
        parser.error(f"refused: {exc}")
    print(json.dumps({"written": str(args.out), "services": sorted(overlay["services"])}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
