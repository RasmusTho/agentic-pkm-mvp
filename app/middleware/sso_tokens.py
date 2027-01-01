"""Checks SSO access tokens for every surface that accepts them (ADR-0072).

This module answers only *who is calling*: it verifies a token against one provider with cached
signing keys and returns the stable subject. Each surface keeps its own list of admitted callers and
decides what they may do. It has no Product or Builder dependency, so both can use it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

_LOG = logging.getLogger("mimer.agent_sso")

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
#: How long one request waits for a key download before it uses what is cached, or is refused.
KEY_WAIT_SECONDS = 4.0
MAX_KEY_SET_BYTES = 64 * 1024


class TokenRefused(Exception):
    """The presented token does not admit this request."""

    def __init__(self, status_code: int, detail: str, reason: str) -> None:
        super().__init__(reason)
        self.status_code = status_code
        #: Sent to the caller; deliberately coarse.
        self.detail = detail
        #: Logged for the operator; never contains token material.
        self.reason = reason


def invalid(reason: str) -> TokenRefused:
    return TokenRefused(401, "agent_token_invalid", reason)


def unavailable(reason: str) -> TokenRefused:
    return TokenRefused(503, "agent_sign_in_unavailable", reason)


def required_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("text")
    return value


def https_url(value: Any) -> str:
    parts = urlsplit(required_text(value))
    _ = parts.port  # raises ValueError when malformed
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("url")
    return str(value)


def looks_like_token(value: str) -> bool:
    """Whether a presented bearer has the three-part shape of a signed token."""

    return value.count(".") == 2


def contains_token(value: str) -> bool:
    """Whether text contains a signed token: two encoded JSON objects and a signature.

    Splitting keeps the work linear in the length of the text.
    """

    for word in re.split(r"[^A-Za-z0-9_.-]+", value):
        parts = word.split(".")
        for header, payload, signature in zip(parts, parts[1:], parts[2:]):
            if "eyJ" in header and payload.startswith("eyJ") and len(signature) >= 16:
                return True
    return False


def fetch_key_set(url: str) -> bytes:
    deadline = time.monotonic() + 2 * KEY_FETCH_TIMEOUT_SECONDS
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
            if time.monotonic() > deadline:
                # The client's own timeout restarts with every chunk.
                raise TimeoutError("key set download")
        return bytes(content)


class SigningKeys:
    """Cached public keys of one provider; an outage never widens or extends access.

    A caller can invent key ids, and a download can hang (a name lookup has no timeout). So a
    download runs in one thread of its own, never in the pool that serves requests, and a request
    waits for it without holding a thread. Requests without a token are therefore unaffected.
    """

    def __init__(
        self,
        url: str,
        *,
        fetch: Callable[[str], bytes],
        clock: Callable[[], float] = time.monotonic,
        wait_seconds: float = KEY_WAIT_SECONDS,
    ) -> None:
        self._url, self._fetch, self._clock, self._wait = url, fetch, clock, wait_seconds
        self._lock = threading.Lock()
        self._cache: tuple[dict[str, jwt.PyJWK], float] = ({}, float("-inf"))
        self._download: Future[None] | None = None
        self._finished_at = float("-inf")

    async def get(self, key_id: str) -> jwt.PyJWK:
        key = self._cached(key_id, KEY_REFRESH_SECONDS)
        if key is not None:
            return key
        download = self._start_download()
        if download is not None:
            await asyncio.wait({asyncio.wrap_future(download)}, timeout=self._wait)
        key = self._cached(key_id, KEY_MAX_AGE_SECONDS)
        if key is not None:
            return key
        if (download is not None and not download.done()) or (
            self._clock() - self._cache[1] > KEY_MAX_AGE_SECONDS
        ):
            raise unavailable("signing_keys_unavailable")
        raise invalid("signing_key_unknown")

    def _cached(self, key_id: str, max_age: float) -> jwt.PyJWK | None:
        keys, fetched_at = self._cache
        return keys.get(key_id) if self._clock() - fetched_at <= max_age else None

    def _start_download(self) -> Future[None] | None:
        """The running download, a new one, or None when the last one ended too recently."""

        with self._lock:
            if self._download is not None:
                return self._download
            if self._clock() - self._finished_at < KEY_RETRY_SECONDS:
                return None
            download: Future[None] = Future()
            # Marked running so that one cancelled request cannot cancel it for the others.
            download.set_running_or_notify_cancel()
            threading.Thread(
                target=self._run, args=(download,), name="agent-sso-keys", daemon=True
            ).start()
            self._download = download
            return download

    def _run(self, download: Future[None]) -> None:
        try:
            keys = _usable_keys(json.loads(self._fetch(self._url)))
            self._cache = (keys, self._clock())
        except Exception as exc:  # any failure keeps the cached keys and their age
            _LOG.warning("agent_sso op=refresh_keys outcome=failed kind=%s", type(exc).__name__)
        finally:
            with self._lock:
                self._download, self._finished_at = None, self._clock()
            download.set_result(None)


def _usable_keys(document: Any) -> dict[str, jwt.PyJWK]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("key set")
    keys: dict[str, jwt.PyJWK] = {}
    for entry in document["keys"]:
        if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
            continue
        if "d" in entry:  # a published private key proves nothing
            continue
        try:
            key = jwt.PyJWK(entry)
        except (jwt.PyJWTError, ValueError, TypeError):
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


class TokenVerifier:
    """Verifies tokens and keeps one signing-key cache per provider."""

    def __init__(self, fetch: Callable[[str], bytes] | None = None) -> None:
        self._fetch = fetch
        self._keys: dict[str, SigningKeys] = {}

    async def subject(self, token: str, *, issuer: str, audience: str, jwks_url: str) -> str:
        """Return the stable subject this token identifies, or raise ``TokenRefused``."""

        if len(token) > MAX_TOKEN_BYTES:
            raise invalid("token_too_large")
        try:
            header = jwt.get_unverified_header(token)
        except (jwt.PyJWTError, ValueError) as exc:
            raise invalid("token_malformed") from exc
        key_id, algorithm = header.get("kid"), header.get("alg")
        if not isinstance(algorithm, str) or algorithm not in ALGORITHMS:
            raise invalid("token_header_unacceptable")
        if not isinstance(key_id, str) or not key_id:
            raise invalid("token_header_unacceptable")
        key = await self._signing_keys(jwks_url).get(key_id)
        try:
            claims: Mapping[str, Any] = jwt.decode(
                token,
                key=key,
                # The key decides the algorithm, never the token.
                algorithms=[key.algorithm_name],
                audience=audience,
                issuer=issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
            lifetime = float(claims["exp"]) - float(claims["iat"])
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
            raise invalid(f"token_rejected_{type(exc).__name__}") from exc
        if not 0 < lifetime <= MAX_LIFETIME_SECONDS:
            raise invalid("token_lifetime_too_long")
        if claims["aud"] not in (audience, [audience]):
            # A token that is also meant for another service or channel is not ours alone.
            raise invalid("token_audience_not_exclusive")
        return str(claims["sub"])

    def _signing_keys(self, url: str) -> SigningKeys:
        keys = self._keys.get(url)
        if keys is None:
            keys = self._keys.setdefault(url, SigningKeys(url, fetch=self._fetch or fetch_key_set))
        return keys


__all__ = [
    "ALGORITHMS",
    "SigningKeys",
    "TokenRefused",
    "TokenVerifier",
    "contains_token",
    "fetch_key_set",
    "https_url",
    "invalid",
    "looks_like_token",
    "required_text",
    "unavailable",
]
