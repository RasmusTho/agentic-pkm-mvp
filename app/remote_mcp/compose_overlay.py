"""Render the opt-in ADR-0070 remote MCP services for one channel stack (#6692).

The remote ingress wraps the runtime app, so it must run with exactly the API's image, user,
vault, database and secret environment. That configuration differs per channel, and the deploy
wrapper assembles it from transient inputs, so it is neither copied by hand nor re-resolved from
the compose files: this renderer reads the *running* API container (``docker inspect``) and
writes one self-contained compose file in the same compose project with:

* ``remote-ingress``: the API's image, user, environment, mounts and network, serving only a
  Unix socket in a host directory that only the remote entrypoint shares. No TCP listener, no
  published port. It runs the API's instance-state preflight first.
* ``remote-mcp``: the public entrypoint (the Funnel backend). Host network so its loopback
  listener is the host's loopback; no published port, no LAN bind.
* ``remote-consent``: the tailnet-only authorization and consent surface (the Serve backend),
  also on the host loopback.
* ``remote-admin``: a one-off operator container behind a profile (no network, no log driver),
  the only place the grant, credential and OAuth files are writable.

Nothing here turns anything on: the default channel stack is unchanged, every channel deploy
removes these services first (``scripts/deploy_channel.sh``), and Funnel and Serve stay operator
steps.

The rendered file carries the API's environment, host secrets included, so the inspect output is
read from stdin and the result is written only owner-only to a file. The remote profile's own
secrets (grant, remote credential, OAuth config and store) are separate owner-only files under
one host state directory, mounted at a fixed container path (``CONTAINER_STATE_DIR``); the OAuth
config written by ``oauth provision`` must use these container paths.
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


class OverlayError(ValueError):
    """The running API cannot carry the remote profile."""


def _healthcheck(code: str, argument: str) -> dict[str, Any]:
    """A connect-only probe of the service's own listener (#7001).

    Without one, each service inherits the image's API probe of ``127.0.0.1:8000/readyz``, which
    none of them serves, and stays ``unhealthy`` for good. The probes send nothing and read no
    credential.
    """
    return {
        "test": ["CMD", "python", "-c", code, argument],
        "interval": "30s",
        "timeout": "10s",
        "start_period": "20s",
        "retries": 3,
    }


_UDS_PROBE = (
    "import socket, sys; s = socket.socket(socket.AF_UNIX); s.settimeout(5); "
    "s.connect(sys.argv[1]); s.close()"
)
_TCP_PROBE = "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5).close()"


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


def _api_container(inspected: object) -> Mapping[str, Any]:
    if isinstance(inspected, list):
        if len(inspected) != 1:
            raise OverlayError("inspect exactly one running api container")
        inspected = inspected[0]
    if not isinstance(inspected, Mapping) or not isinstance(inspected.get("Config"), Mapping):
        raise OverlayError("input is not `docker inspect` output of a container")
    state = inspected.get("State")
    if not isinstance(state, Mapping) or state.get("Running") is not True:
        raise OverlayError("the api container is not running")
    labels = inspected["Config"].get("Labels") or {}
    if labels.get("com.docker.compose.service") != "api":
        raise OverlayError("the inspected container is not the channel's api service")
    return inspected


def _environment(config: Mapping[str, Any]) -> dict[str, str]:
    environment: dict[str, str] = {}
    for item in config.get("Env") or []:
        if not isinstance(item, str) or not item or item.startswith("="):
            raise OverlayError("malformed container environment")
        if "=" not in item:
            # Docker lists a variable that was declared but unset as a bare key. It is unset
            # in the API container, so it stays unset here (#6669, #6823).
            continue
        key, value = item.split("=", 1)
        environment[key] = value.replace("$", "$$")  # literal values, never interpolated
    return environment


def _mounts(container: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    volumes: list[dict[str, Any]] = []
    external: dict[str, Any] = {}
    for mount in container.get("Mounts") or []:
        kind, target = mount.get("Type"), mount.get("Destination")
        read_only = mount.get("RW") is False
        if kind == "bind":
            volumes.append(_bind(str(mount["Source"]), str(target), read_only=read_only))
        elif kind == "volume":
            name = str(mount["Name"])
            external[name] = {"external": True, "name": name}
            volumes.append(
                {"type": "volume", "source": name, "target": str(target), "read_only": read_only}
            )
        else:
            raise OverlayError(f"unsupported api mount type {kind!r}")
    return volumes, external


def render_overlay(
    inspected: object,
    *,
    state_dir: str,
    public_port: int,
    consent_port: int,
) -> dict[str, Any]:
    """Return a self-contained compose file for the remote services, from the running API.

    The input is ``docker inspect <project>-api-1``: the running container is the authority on
    the API's image, user, environment, mounts and network. Reading it (rather than re-resolving
    the compose files) needs none of the deploy wrapper's transient inputs, and cannot drift
    from what the API actually runs.
    """

    host_state = PurePosixPath(state_dir)
    if not host_state.is_absolute() or ".." in host_state.parts:
        raise OverlayError("state_dir must be an absolute host path")
    if _port(public_port, "public_port") == _port(consent_port, "consent_port"):
        raise OverlayError("the public and consent listeners need separate ports")
    container = _api_container(inspected)
    config = container["Config"]
    labels = config.get("Labels") or {}
    project = labels.get("com.docker.compose.project")
    if not isinstance(project, str) or not project:
        raise OverlayError("the api container has no compose project")
    image = config.get("Image")
    if not isinstance(image, str) or "@sha256:" not in image:
        raise OverlayError("the api service image must be pinned by digest")
    user = _non_root_user(config.get("User"))
    environment = _environment(config)
    if not environment.get("PKM_ENVIRONMENT", "").strip():
        raise OverlayError("the api service has no PKM_ENVIRONMENT channel")
    network_mode = (container.get("HostConfig") or {}).get("NetworkMode")
    networks = sorted((container.get("NetworkSettings") or {}).get("Networks") or {})
    if network_mode in ("host", "none") or not networks:
        raise OverlayError("the api container has no compose network")
    api_volumes, external_volumes = _mounts(container)
    log_config = (container.get("HostConfig") or {}).get("LogConfig") or {}

    def path(*parts: str) -> str:
        return str(host_state.joinpath(*parts))

    def mount(name: str, *, read_only: bool) -> dict[str, Any]:
        return _bind(path(name), f"{CONTAINER_STATE_DIR}/{name}", read_only=read_only)

    ingress: dict[str, Any] = {
        "image": image,
        "user": user,
        "restart": "no",
        "working_dir": config.get("WorkingDir") or "/app",
        "environment": environment,
        # The API's own network, to reach the database exactly as the API does. The socket is
        # the ingress's only listener; nothing is published.
        "networks": {name: {} for name in networks},
        "volumes": [*api_volumes, mount("grant", read_only=True), mount("run", read_only=False)],
    }
    if log_config.get("Type"):
        ingress["logging"] = {
            "driver": log_config["Type"],
            "options": dict(log_config.get("Config") or {}),
        }
    # The same read-only instance-state preflight the API runs (deployment lease, restart fence,
    # runtime floor) gates the ingress before it serves, so it never writes past a fence.
    ingress["command"] = [
        "/bin/sh",
        "-c",
        'python -m app.instance.runtime preflight --channel "$$PKM_ENVIRONMENT"'
        " --instance-state-root /app/instance-state --host-global-root /app/instance-ownership"
        " --consumer api"
        f" && exec python -m app.api.remote_ingress --uds {INGRESS_SOCKET} --grant-path {GRANT_PATH}",
    ]
    ingress["healthcheck"] = _healthcheck(_UDS_PROBE, INGRESS_SOCKET)
    api = {"logging": ingress["logging"]} if "logging" in ingress else {}

    def light(command: list[str], volumes: list[dict[str, Any]], port: int) -> dict[str, Any]:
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
            "healthcheck": _healthcheck(_TCP_PROBE, str(port)),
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
        public_port,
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
        consent_port,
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
    overlay["name"] = project
    overlay["networks"] = {name: {"external": True, "name": name} for name in networks}
    if external_volumes:
        overlay["volumes"] = external_volumes
    return overlay


def write_private(path: Path, overlay: Mapping[str, Any]) -> None:
    """Write the overlay owner-only: it carries the API's environment, secrets included."""

    if not path.is_absolute():
        raise OverlayError("--out must be an absolute path")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".remote-overlay-")
    try:
        if os.geteuid() == 0:
            # A root deploy re-renders on the operator's behalf (#6823): keep the file owned
            # like its state directory, so the operator's own compose commands still read it.
            parent = os.stat(path.parent)
            os.fchown(fd, parent.st_uid, parent.st_gid)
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
            "Render the opt-in remote MCP services from `docker inspect <project>-api-1` read on"
            " stdin. The output holds secrets: it is written owner-only to --out and never to"
            " stdout."
        ),
    )
    parser.add_argument("--state-dir", required=True, help="absolute owner-only host directory")
    parser.add_argument("--public-port", type=int, required=True)
    parser.add_argument("--consent-port", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True, help="absolute path, written 0600")
    args = parser.parse_args(argv)
    try:
        overlay = render_overlay(
            json.load(sys.stdin),
            state_dir=args.state_dir,
            public_port=args.public_port,
            consent_port=args.consent_port,
        )
        write_private(args.out, overlay)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(f"refused: {type(exc).__name__}: {exc}")
    print(json.dumps({"written": str(args.out), "services": sorted(overlay["services"])}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
