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
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx
import jwt
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import AGENT_IDENTITY_STATE_KEY, AgentIdentity
from app.config.environment import active_environment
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

#: Asymmetric only: a shared-secret or unsigned token is never acceptable.
ALGORITHMS = frozenset({"RS256", "ES256", "ES384", "ES512"})
MAX_LIFETIME_SECONDS = 600
LEEWAY_SECONDS = 60
MAX_TOKEN_BYTES = 8 * 1024
MIN_RSA_BITS = 2048

KEY_REFRESH_SECONDS = 300
KEY_RETRY_SECONDS = 30
#: Tokens live at most 10 minutes, so keys older than this only serve tokens that a sign-in
#: service we cannot reach has issued since. One hour covers a short interruption.
KEY_MAX_AGE_SECONDS = 3600
KEY_FETCH_TIMEOUT_SECONDS = 3.0
MAX_KEY_SET_BYTES = 64 * 1024

_AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class TokenRefused(Exception):
    """The presented token does not admit this request."""

    def __init__(self, status_code: int, detail: str, reason: str) -> None:
        super().__init__(reason)
        self.status_code = status_code
        #: Sent to the caller; deliberately coarse.
        self.detail = detail
        #: Logged for the operator; never contains token material.
        self.reason = reason


def _invalid(reason: str) -> TokenRefused:
    return TokenRefused(401, "agent_token_invalid", reason)


def _unavailable(reason: str) -> TokenRefused:
    return TokenRefused(503, "agent_sign_in_unavailable", reason)


class AgentSsoConfig:
    """The host-owned provider settings and list of admitted agents."""

    def __init__(self, raw: Any) -> None:
        if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
            raise ValueError("schema")
        self.issuer = _https_url(raw["issuer"])
        self.jwks_url = _https_url(raw["jwks_url"])
        self.audience = _text(raw["audience"])
        if raw["channel"] != active_environment():
            # A file copied from another channel must not admit that channel's tokens.
            raise ValueError("channel")
        self.agents: dict[str, AgentIdentity] = {}
        names: set[str] = set()
        for entry in raw["agents"]:
            subject, name = _text(entry["subject"]), _text(entry["name"])
            scopes = entry["scopes"]
            if not isinstance(scopes, list) or not set(scopes) <= set(SCOPE_ROUTES):
                raise ValueError("agent scopes")
            if _AGENT_NAME.fullmatch(name) is None:
                raise ValueError("agent name")
            if subject in self.agents or name in names:
                raise ValueError("duplicate agent")
            names.add(name)
            self.agents[subject] = AgentIdentity(name=name, scopes=frozenset(scopes))


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("text")
    return value


def _https_url(value: Any) -> str:
    parts = urlsplit(_text(value))
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("url")
    return str(value)


def load_config(path: Path) -> AgentSsoConfig:
    try:
        return AgentSsoConfig(json.loads(read_owner_only(path)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _unavailable("config_unusable") from exc


def fetch_key_set(url: str) -> bytes:
    with httpx.stream(
        "GET", url, timeout=KEY_FETCH_TIMEOUT_SECONDS, follow_redirects=False
    ) as response:
        if response.status_code != 200:
            raise ValueError("key set status")
        content = bytearray()
        for chunk in response.iter_bytes():
            content += chunk
            if len(content) > MAX_KEY_SET_BYTES:
                raise ValueError("key set size")
        return bytes(content)


class SigningKeys:
    """Cached public keys of one provider; an outage never widens or extends access."""

    def __init__(
        self,
        url: str,
        *,
        fetch: Callable[[str], bytes],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url, self._fetch, self._clock = url, fetch, clock
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None

    def get(self, key_id: str) -> jwt.PyJWK:
        key = self._current(key_id, KEY_REFRESH_SECONDS)
        if key is not None:
            return key
        with self._lock:
            key = self._current(key_id, KEY_REFRESH_SECONDS)
            if key is not None:
                return key
            self._refresh()
            key = self._current(key_id, KEY_MAX_AGE_SECONDS)
            if key is not None:
                return key
            if self._age() > KEY_MAX_AGE_SECONDS:
                raise _unavailable("signing_keys_unavailable")
            raise _invalid("signing_key_unknown")

    def _age(self) -> float:
        return float("inf") if self._fetched_at is None else self._clock() - self._fetched_at

    def _current(self, key_id: str, max_age: float) -> jwt.PyJWK | None:
        return self._keys.get(key_id) if self._age() <= max_age else None

    def _refresh(self) -> None:
        # A caller can invent key ids, so an attempt is rate-limited whatever its outcome.
        now = self._clock()
        if self._attempted_at is not None and now - self._attempted_at < KEY_RETRY_SECONDS:
            return
        self._attempted_at = now
        try:
            keys = _usable_keys(json.loads(self._fetch(self._url)))
        except (httpx.HTTPError, OSError, ValueError, TypeError, jwt.PyJWTError) as exc:
            _LOG.warning("agent_sso op=refresh_keys outcome=failed kind=%s", type(exc).__name__)
            return
        self._keys, self._fetched_at = keys, now


def _usable_keys(document: Any) -> dict[str, jwt.PyJWK]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("key set")
    keys: dict[str, jwt.PyJWK] = {}
    for entry in document["keys"]:
        if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
            continue
        try:
            key = jwt.PyJWK(entry)
        except jwt.PyJWTError:
            continue
        if not key.key_id or key.algorithm_name not in ALGORITHMS:
            continue
        if key.key_type == "RSA" and key.key.key_size < MIN_RSA_BITS:
            continue
        if key.key_id in keys:
            raise ValueError("duplicate key id")
        keys[key.key_id] = key
    if not keys:
        raise ValueError("no usable signing key")
    return keys


def verify_token(token: str, config: AgentSsoConfig, keys: SigningKeys) -> AgentIdentity:
    """Return the admitted agent this token identifies, or raise ``TokenRefused``."""

    if len(token) > MAX_TOKEN_BYTES:
        raise _invalid("token_too_large")
    try:
        header = jwt.get_unverified_header(token)
    except (jwt.PyJWTError, ValueError) as exc:
        raise _invalid("token_malformed") from exc
    key_id = header.get("kid")
    if header.get("alg") not in ALGORITHMS or not isinstance(key_id, str) or not key_id:
        raise _invalid("token_header_unacceptable")
    key = keys.get(key_id)
    try:
        claims: Mapping[str, Any] = jwt.decode(
            token,
            key=key,
            # The key decides the algorithm, never the token.
            algorithms=[key.algorithm_name],
            audience=config.audience,
            issuer=config.issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
        lifetime = float(claims["exp"]) - float(claims["iat"])
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise _invalid(f"token_rejected_{type(exc).__name__}") from exc
    if not 0 < lifetime <= MAX_LIFETIME_SECONDS:
        raise _invalid("token_lifetime_too_long")
    if claims["aud"] not in (config.audience, [config.audience]):
        # A token that is also meant for another service or channel is not ours alone.
        raise _invalid("token_audience_not_exclusive")
    agent = config.agents.get(claims["sub"])
    if agent is None:
        raise TokenRefused(403, "agent_not_admitted", "subject_not_listed")
    return agent


class AgentSignIn:
    """Judge a presented agent token before the application sees the request."""

    def __init__(self, app: ASGIApp, *, fetch: Callable[[str], bytes] | None = None) -> None:
        self._app = app
        self._fetch = fetch
        self._keys: dict[str, SigningKeys] = {}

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
            agent = await anyio.to_thread.run_sync(self._judge, Path(path), presented)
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

    def _judge(self, path: Path, presented: list[bytes]) -> AgentIdentity:
        if len(presented) != 1:
            raise _invalid("several_authorization_headers")
        config = load_config(path)
        keys = self._keys.get(config.jwks_url)
        if keys is None:
            keys = self._keys.setdefault(
                config.jwks_url, SigningKeys(config.jwks_url, fetch=self._fetch or fetch_key_set)
            )
        token = presented[0].decode("latin-1").strip()[len("bearer") :].strip()
        return verify_token(token, config, keys)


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
    "ALGORITHMS",
    "AgentSignIn",
    "AgentSsoConfig",
    "CONFIG_PATH_ENV",
    "CONFIG_SCHEMA",
    "SCOPE_ROUTES",
    "SigningKeys",
    "TokenRefused",
    "fetch_key_set",
    "load_config",
    "verify_token",
]
