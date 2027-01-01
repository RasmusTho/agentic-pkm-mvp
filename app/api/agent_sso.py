"""Agent sign-in with SSO access tokens for the Product API (ADR-0072, #7080).

SSO answers *who is calling*; this module keeps answering *what the caller may do*:

* a presented bearer token is judged before any route runs, and a refused token never falls
  back to loopback trust or the API key in the same request;
* signature, issuer, audience, expiry and lifetime are checked locally with cached signing
  keys, so requests do not depend on a call to the sign-in service;
* only agents on the host-owned list are admitted, each for its listed scopes. The list is read
  on every request, so removing an agent takes effect on the next one, also when SSO is down.

Off by default: without ``MIMER_AGENT_SSO_CONFIG_PATH`` nothing changes and an ``Authorization``
header is ignored, as before. Requests without a token are never affected, so the owner cannot be
locked out by a broken configuration or an SSO outage. Tokens are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import AGENT_IDENTITY_STATE_KEY, AgentIdentity
from app.config.environment import active_environment
from app.middleware.sso_tokens import (
    TokenRefused,
    TokenVerifier,
    https_url,
    invalid,
    required_text,
    unavailable,
)
from app.remote_mcp.grant import read_owner_only

_LOG = logging.getLogger("mimer.agent_sso")

CONFIG_PATH_ENV = "MIMER_AGENT_SSO_CONFIG_PATH"
CONFIG_SCHEMA = "mimer_agent_sso.v1"

#: Scope -> the routes it opens. The names are the operations of the local Mimer MCP server. A
#: route that is not listed here refuses every agent token.
SCOPE_ROUTES: dict[str, frozenset[tuple[str, str]]] = {
    "mimer.health": frozenset(
        {("GET", "/healthz"), ("GET", "/readyz"), ("GET", "/version"), ("GET", "/api/status")}
    ),
    "mimer.search": frozenset({("GET", "/search")}),
    "mimer.ask": frozenset({("POST", "/api/ask")}),
    "mimer.read_note": frozenset({("GET", "/api/artifacts/note")}),
    "mimer.capture": frozenset({("POST", "/api/companion/capture")}),
}

_AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class AgentSsoConfig:
    """The host-owned provider settings and list of admitted agents."""

    def __init__(self, raw: Any) -> None:
        if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
            raise ValueError("schema")
        self.issuer = https_url(raw["issuer"])
        self.jwks_url = https_url(raw["jwks_url"])
        self.audience = required_text(raw["audience"])
        if raw["channel"] != active_environment():
            # A file copied from another channel must not admit that channel's tokens.
            raise ValueError("channel")
        self.agents: dict[str, AgentIdentity] = {}
        names: set[str] = set()
        for entry in raw["agents"]:
            subject, name = required_text(entry["subject"]), required_text(entry["name"])
            scopes = entry["scopes"]
            if not isinstance(scopes, list) or not set(scopes) <= set(SCOPE_ROUTES):
                raise ValueError("agent scopes")
            if _AGENT_NAME.fullmatch(name) is None:
                raise ValueError("agent name")
            if subject in self.agents or name in names:
                raise ValueError("duplicate agent")
            names.add(name)
            self.agents[subject] = AgentIdentity(name=name, scopes=frozenset(scopes))


def load_config(path: Path) -> AgentSsoConfig:
    try:
        return AgentSsoConfig(json.loads(read_owner_only(path)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise unavailable("config_unusable") from exc


class AgentSignIn:
    """Judge a presented agent token before the application sees the request."""

    def __init__(self, app: ASGIApp, *, fetch: Callable[[str], bytes] | None = None) -> None:
        self._app = app
        self._verifier = TokenVerifier(fetch)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = os.getenv(CONFIG_PATH_ENV, "").strip()
        if not path or scope["type"] not in {"http", "websocket"}:
            await self._app(scope, receive, send)
            return
        presented = [
            value for name, value in scope.get("headers") or [] if name.lower() == b"authorization"
        ]
        if not any(value.strip().lower().startswith(b"bearer") for value in presented):
            await self._app(scope, receive, send)
            return
        method = scope.get("method", "WEBSOCKET")
        try:
            agent = await self._judge(Path(path), presented)
            if not any((method, scope["path"]) in SCOPE_ROUTES[item] for item in agent.scopes):
                raise TokenRefused(403, "agent_route_not_granted", f"route_not_granted agent={agent.name}")
        except TokenRefused as refused:
            _LOG.warning("agent_sso op=admit outcome=refused reason=%s", refused.reason)
            await _refuse(scope, send, refused)
            return
        _LOG.info(
            "agent_sso op=admit outcome=admitted agent=%s route=%s %s",
            agent.name, method, scope["path"],
        )
        state = {**(scope.get("state") or {}), AGENT_IDENTITY_STATE_KEY: agent}
        await self._app({**scope, "state": state}, receive, send)

    async def _judge(self, path: Path, presented: list[bytes]) -> AgentIdentity:
        if len(presented) != 1:
            raise invalid("several_authorization_headers")
        config = await anyio.to_thread.run_sync(load_config, path)
        token = presented[0].decode("latin-1").strip()[len("bearer") :].strip()
        subject = await self._verifier.subject(
            token, issuer=config.issuer, audience=config.audience, jwks_url=config.jwks_url
        )
        agent = config.agents.get(subject)
        if agent is None:
            raise TokenRefused(403, "agent_not_admitted", "subject_not_listed")
        return agent


async def _refuse(scope: Scope, send: Send, refused: TokenRefused) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    body = json.dumps({"detail": refused.detail}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if refused.status_code == 401:
        headers.append((b"www-authenticate", b'Bearer error="invalid_token"'))
    await send({"type": "http.response.start", "status": refused.status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


__all__ = [
    "AgentSignIn",
    "AgentSsoConfig",
    "CONFIG_PATH_ENV",
    "CONFIG_SCHEMA",
    "SCOPE_ROUTES",
    "load_config",
]
