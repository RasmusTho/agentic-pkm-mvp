"""Agent sign-in with SSO access tokens on the Product API (ADR-0072, #7080)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.auth as auth_module
from app.api.routes import capture
from app.api.agent_sso import (
    CONFIG_PATH_ENV,
    CONFIG_SCHEMA,
    SCOPE_ROUTES,
    AgentSignIn,
)
from app.api.app import app as product_app
from app.auth import agent_identity, require_api_key, require_loopback_or_api_key, resolve_auth_subject
from app.config.environment import active_environment
from app.middleware.sso_tokens import (
    KEY_MAX_AGE_SECONDS,
    KEY_REFRESH_SECONDS,
    KEY_RETRY_SECONDS,
    MAX_KEY_SET_BYTES,
    SigningKeys,
    TokenRefused,
    _usable_keys,
    fetch_key_set,
)
from tests._route_introspection import openapi_paths
from tests.api._vault_test_helpers import bind_initialized_vault

ISSUER = "https://sso.example.invalid/application/o/mimer-test/"
JWKS_URL = "https://sso.example.invalid/application/o/mimer-test/jwks/"
AUDIENCE = "mimer-test"
SUBJECT = "stable-subject-of-reader"
API_KEY = "configured-key"

_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_EC = ec.generate_private_key(ec.SECP256R1())


def _public(key, kid: str, algorithm: str) -> dict:
    maker = jwt.algorithms.ECAlgorithm if algorithm.startswith("ES") else jwt.algorithms.RSAAlgorithm
    return {**maker.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig", "alg": algorithm}


KEY_SET = {
    "keys": [
        _public(_RSA, "k1", "RS256"),
        _public(_EC, "k2", "ES256"),
        {"kty": "oct", "kid": "shared", "alg": "HS256", "k": "c2hhcmVkLXNlY3JldC1zaGFyZWQtc2VjcmV0LTMyYg"},
    ]
}


def _token(*, key=_RSA, kid: str | None = "k1", algorithm: str = "RS256", drop=(), **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "iat": now, "exp": now + 300, **claims,
    }
    for name in drop:
        payload.pop(name)
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid} if kid else None)


class Provider:
    """The sign-in service, as far as the API sees it."""

    def __init__(self) -> None:
        self.document: object = KEY_SET
        self.up = True
        self.calls = 0

    def __call__(self, url: str) -> bytes:
        assert url == JWKS_URL
        self.calls += 1
        if not self.up:
            raise OSError("unreachable")
        return json.dumps(self.document).encode()


def _write_config(path: Path, **overrides) -> None:
    config = {
        "schema": CONFIG_SCHEMA,
        "channel": "test",
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "jwks_url": JWKS_URL,
        "agents": [
            {"subject": SUBJECT, "name": "reader", "scopes": ["mimer.search", "mimer.health"]},
            {"subject": "stable-subject-of-writer", "name": "writer", "scopes": ["mimer.capture"]},
        ],
        **overrides,
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    path.chmod(0o600)


def _echo_app() -> FastAPI:
    api = FastAPI()

    def seen(request: Request) -> dict:
        agent = agent_identity(request)
        return {
            "agent": agent.name if agent else None,
            "subject": resolve_auth_subject(request, request.headers.get("x-api-key")),
        }

    for route in ("/search", "/healthz", "/api/artifacts/note"):
        api.get(route)(seen)
    api.post("/api/companion/capture")(seen)

    @api.get("/admin", dependencies=[Depends(require_loopback_or_api_key)])
    def admin() -> dict:
        return {"ok": True}

    @api.get("/keyed", dependencies=[Depends(require_api_key)])
    def keyed() -> dict:
        return {"ok": True}

    return api


@pytest.fixture()
def config_path(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "agent-sso.json"
    _write_config(path)
    monkeypatch.setenv(CONFIG_PATH_ENV, str(path))
    monkeypatch.setenv("PKM_ENVIRONMENT", "test")
    monkeypatch.setattr(auth_module.settings, "api_key", API_KEY)
    return path


@pytest.fixture()
def provider() -> Provider:
    return Provider()


@pytest.fixture()
def client(config_path, provider) -> TestClient:
    # Loopback on purpose: a refused token must not fall back to loopback trust.
    return TestClient(AgentSignIn(_echo_app(), fetch=provider), client=("127.0.0.1", 5))


def _bearer(token: str, **headers: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **headers}


def _now(offset: int) -> int:
    return int(time.time()) + offset


@pytest.mark.parametrize("algorithm", [["RS256"], {"name": "RS256"}, 256, None, "missing"])
def test_token_with_a_non_text_algorithm_is_refused(client, algorithm) -> None:
    head, body, signature = _token().split(".")
    header = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))
    header["alg"] = algorithm
    if algorithm == "missing":
        del header["alg"]
    head = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
    response = client.get("/search", headers=_bearer(f"{head}.{body}.{signature}"))
    assert response.status_code == 401, response.text


def test_token_validation_matrix(client) -> None:
    """A valid token is its own agent; every other token is refused, with no fallback."""

    for token in (
        _token(),
        _token(key=_EC, kid="k2", algorithm="ES256"),
        _token(aud=[AUDIENCE]),
        # Within the accepted clock difference.
        _token(iat=_now(30), exp=_now(330)),
    ):
        response = client.get("/search", headers=_bearer(token))
        assert response.status_code == 200, response.text
        assert response.json() == {"agent": "reader", "subject": "agent_sso_token"}

    writer = client.post(
        "/api/companion/capture", headers=_bearer(_token(sub="stable-subject-of-writer"))
    )
    assert writer.json()["agent"] == "writer"

    unsigned = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "iat": _now(0), "exp": _now(300)},
        None, algorithm="none", headers={"kid": "k1"},
    )
    head, body, signature = _token().split(".")
    refused = {
        "issuer": _token(iss="https://other.example.invalid/"),
        "audience": _token(aud="another-service"),
        "channel": _token(aud="mimer-prod"),
        "several audiences": _token(aud=[AUDIENCE, "mimer-prod"]),
        "signature by another key": _token(key=_OTHER),
        "altered signature": ".".join([head, body, signature[::-1]]),
        "unknown key id": _token(kid="k9"),
        "no key id": _token(kid=None),
        "unsigned": unsigned,
        "shared secret": _token(key="shared-secret-shared-secret-32b", kid="shared", algorithm="HS256"),
        "algorithm other than the key's": _token(algorithm="RS512"),
        "expired": _token(iat=_now(-400), exp=_now(-100)),
        "issued in the future": _token(iat=_now(75), exp=_now(400)),
        "just past the clock difference": _token(iat=_now(-300), exp=_now(-65)),
        "never expires": _token(exp=float("inf")),
        "lives too long": _token(exp=_now(601)),
        "no expiry": _token(drop=("exp",)),
        "no issue time": _token(drop=("iat",)),
        "no subject": _token(drop=("sub",)),
        "no audience": _token(drop=("aud",)),
        "malformed": "not-a-token",
        "empty": "",
        "oversized": _token(padding="x" * 9000),
    }
    for case, token in refused.items():
        for headers in ({}, {"X-API-Key": API_KEY}):
            response = client.get("/search", headers=_bearer(token, **headers))
            assert (response.status_code, response.json()) == (
                401, {"detail": "agent_token_invalid"},
            ), case

    # A signed identity that is not on the list, whatever it calls itself.
    unlisted = client.get(
        "/search", headers=_bearer(_token(sub="somebody", name="reader", preferred_username="reader"))
    )
    assert (unlisted.status_code, unlisted.json()["detail"]) == (403, "agent_not_admitted")


def test_unconfigured_provider_preserves_existing_authentication(
    monkeypatch, provider, tmp_path
) -> None:
    monkeypatch.delenv(CONFIG_PATH_ENV, raising=False)
    monkeypatch.setattr(auth_module.settings, "api_key", API_KEY)
    monkeypatch.setattr(auth_module.settings, "companion_trusted_proxy_hosts", "")
    plain, wrapped = _echo_app(), AgentSignIn(_echo_app(), fetch=provider)
    statuses = set()
    for host in ("127.0.0.1", "203.0.113.10"):
        for route in ("/search", "/admin", "/keyed"):
            for key in ({}, {"X-API-Key": API_KEY}, {"X-API-Key": "wrong"}):
                for authorization in ({}, {"Authorization": f"Bearer {_token()}"}):
                    headers = {**key, **authorization}
                    before = TestClient(plain, client=(host, 5), raise_server_exceptions=False).get(
                        route, headers=headers
                    )
                    after = TestClient(wrapped, client=(host, 5), raise_server_exceptions=False).get(
                        route, headers=headers
                    )
                    assert (after.status_code, after.content) == (before.status_code, before.content)
                    statuses.add(after.status_code)
    assert {200, 401} <= statuses
    assert provider.calls == 0


def test_owner_access_survives_a_broken_configuration_and_an_outage(
    client, config_path, provider
) -> None:
    provider.up = False
    config_path.write_text("{", encoding="utf-8")
    remote = TestClient(client.app, client=("203.0.113.10", 5))
    assert client.get("/admin").status_code == 200
    assert remote.get("/admin", headers={"X-API-Key": API_KEY}).status_code == 200
    # Another scheme is not an agent token.
    assert client.get("/admin", headers={"Authorization": "Basic eDp5"}).status_code == 200
    assert client.get("/search", headers=_bearer(_token())).status_code == 503


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema": "other"},
        {"channel": "prod"},
        {"issuer": "http://sso.example.invalid/"},
        {"jwks_url": "http://sso.example.invalid/jwks/"},
        {"jwks_url": "https://sso.example.invalid:abc/jwks/"},
        {"audience": ""},
        {"agents": [{"subject": SUBJECT, "name": "reader", "scopes": ["mimer.everything"]}]},
        {"agents": [{"subject": SUBJECT, "name": "a b", "scopes": []}]},
        {"agents": [{"subject": SUBJECT, "name": n, "scopes": []} for n in ("one", "two")]},
        {"agents": None},
    ],
)
def test_unusable_configuration_admits_nobody(client, config_path, overrides) -> None:
    _write_config(config_path, **overrides)
    response = client.get("/search", headers=_bearer(_token()))
    assert (response.status_code, response.json()["detail"]) == (503, "agent_sign_in_unavailable")


def test_configuration_readable_by_others_or_missing_admits_nobody(client, config_path) -> None:
    config_path.chmod(0o644)
    assert client.get("/search", headers=_bearer(_token())).status_code == 503
    config_path.unlink()
    assert client.get("/search", headers=_bearer(_token())).status_code == 503


def test_an_agent_reaches_only_its_granted_routes(client) -> None:
    headers = _bearer(_token())
    assert client.get("/healthz", headers=headers).status_code == 200
    for method, route in (
        ("POST", "/api/companion/capture"),
        ("GET", "/api/artifacts/note"),
        ("GET", "/admin"),
        ("GET", "/keyed"),
        ("GET", "/search/"),
        ("POST", "/search"),
    ):
        response = client.request(method, route, headers={**headers, "X-API-Key": API_KEY})
        assert (response.status_code, response.json()["detail"]) == (403, "agent_route_not_granted")


def test_local_administration_refuses_an_agent_even_from_loopback() -> None:
    state = {auth_module.AGENT_IDENTITY_STATE_KEY: auth_module.AgentIdentity("reader", frozenset())}
    request = Request(
        {"type": "http", "headers": [], "client": ("127.0.0.1", 5), "state": state}
    )
    with pytest.raises(auth_module.HTTPException) as refused:
        require_loopback_or_api_key(request, None)
    assert (refused.value.status_code, refused.value.detail) == (403, "agent_subject_not_admitted")


def test_removing_an_agent_takes_effect_on_the_next_request_while_sso_is_down(
    client, config_path, provider
) -> None:
    headers = _bearer(_token())
    assert client.get("/search", headers=headers).status_code == 200
    provider.up = False
    assert client.get("/search", headers=headers).status_code == 200
    _write_config(config_path, agents=[])
    assert client.get("/search", headers=headers).status_code == 403
    assert provider.calls == 1


def test_several_authorization_headers_are_refused(client) -> None:
    pairs = [("Authorization", "Basic eDp5"), ("Authorization", f"Bearer {_token()}")]
    assert client.get("/search", headers=pairs).status_code == 401
    assert client.get("/admin", headers={"Authorization": "bearer\tx"}).status_code == 401


def test_tokens_are_never_logged(client, caplog) -> None:
    good, bad = _token(), _token(iss="https://other.example.invalid/")
    with caplog.at_level(logging.DEBUG):
        client.get("/search", headers=_bearer(good))
        client.get("/search", headers=_bearer(bad))
    assert "agent=reader" in caplog.text and "InvalidIssuerError" in caplog.text
    for part in (*good.split("."), *bad.split("."), SUBJECT, "other.example"):
        assert part not in caplog.text


def _get(keys: SigningKeys, key_id: str):
    return asyncio.run(keys.get(key_id))


def test_signing_keys_are_cached_rotated_and_expire(provider) -> None:
    now = [0.0]
    keys = SigningKeys(JWKS_URL, fetch=provider, clock=lambda: now[0])
    assert [_get(keys, name).key_id for name in ("k1", "k2")] == ["k1", "k2"]
    assert provider.calls == 1

    # Invented key ids cannot make the API hammer the sign-in service.
    for _ in range(5):
        with pytest.raises(TokenRefused) as unknown:
            _get(keys, "k9")
        assert unknown.value.status_code == 401
    assert provider.calls == 1

    # A rotated key is picked up, and a withdrawn one stops working.
    now[0] = KEY_RETRY_SECONDS + 1
    provider.document = {"keys": [_public(_OTHER, "k9", "RS256")]}
    assert _get(keys, "k9").key_id == "k9"
    with pytest.raises(TokenRefused):
        _get(keys, "k1")

    # An outage is survived with the cached keys, but not for ever.
    provider.up = False
    now[0] += KEY_REFRESH_SECONDS + 1
    assert _get(keys, "k9").key_id == "k9"
    now[0] += KEY_MAX_AGE_SECONDS
    with pytest.raises(TokenRefused) as expired:
        _get(keys, "k9")
    assert expired.value.status_code == 503


def test_a_hanging_download_delays_nobody_without_a_token(config_path, monkeypatch) -> None:
    """More callers with invented key ids than request threads, while the service hangs."""

    release, started = threading.Event(), []

    def hang(_url: str) -> bytes:
        started.append(1)
        release.wait(60)
        return json.dumps(KEY_SET).encode()

    app = AgentSignIn(_echo_app(), fetch=hang)
    app._verifier._keys[JWKS_URL] = SigningKeys(JWKS_URL, fetch=hang, wait_seconds=30)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 5))
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
            stuck = [
                asyncio.create_task(http.get("/search", headers=_bearer(_token(kid=f"x{n}"))))
                for n in range(60)
            ]
            try:
                while not started:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.2)
                owner = await asyncio.wait_for(http.get("/admin"), timeout=10)
                assert owner.status_code == 200
                assert not any(task.done() for task in stuck)
                # A caller that gives up does not end the download for the others.
                stuck[0].cancel()
            finally:
                release.set()
            answers = await asyncio.gather(*stuck[1:])
            assert {answer.status_code for answer in answers} == {401}
            assert (await http.get("/search", headers=_bearer(_token()))).status_code == 200

    asyncio.run(scenario())
    assert len(started) == 1


def test_a_download_that_outlasts_the_wait_uses_only_keys_still_in_date(provider) -> None:
    now, hanging, release = [0.0], [False], threading.Event()

    def fetch(url: str) -> bytes:
        if hanging[0]:
            release.wait(60)
        return provider(url)

    keys = SigningKeys(JWKS_URL, fetch=fetch, clock=lambda: now[0])
    _get(keys, "k1")
    keys._wait = 0.05
    hanging[0] = True
    try:
        now[0] = KEY_REFRESH_SECONDS + 1
        assert _get(keys, "k1").key_id == "k1"
        for key_id, moment in (("k9", now[0]), ("k1", KEY_MAX_AGE_SECONDS + 1)):
            now[0] = moment
            with pytest.raises(TokenRefused) as refused:
                _get(keys, key_id)
            assert refused.value.status_code == 503
    finally:
        release.set()


def test_one_bad_key_does_not_disable_the_others(client, provider) -> None:
    private = {**jwt.algorithms.RSAAlgorithm.to_jwk(_OTHER, as_dict=True), "kid": "p", "alg": "RS256"}
    provider.document = {
        "keys": [
            {**KEY_SET["keys"][0], "kid": "bad", "n": "AQ"},
            {**KEY_SET["keys"][1], "kid": "bad2", "x": "AQ"},
            private,
            {**_public(_OTHER, "enc", "RS256"), "use": "enc"},
            *KEY_SET["keys"],
        ]
    }
    assert client.get("/search", headers=_bearer(_token())).status_code == 200
    for kid in ("p", "enc"):
        assert client.get("/search", headers=_bearer(_token(key=_OTHER, kid=kid))).status_code == 401


def test_a_short_rsa_key_is_not_usable() -> None:
    # Only the public half of a 1024-bit key: an odd modulus with the top bit set.
    modulus = base64.urlsafe_b64encode(b"\xff" * 128).rstrip(b"=").decode()
    short = {**KEY_SET["keys"][0], "kid": "short", "n": modulus}
    assert jwt.PyJWK(short).key.key_size == 1024
    assert set(_usable_keys({"keys": [short, *KEY_SET["keys"]]})) == {"k1", "k2"}


def test_a_websocket_with_a_token_is_closed(client) -> None:
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/search", headers=_bearer(_token())):
            pass
    assert closed.value.code == 1008


@pytest.mark.parametrize(
    "document",
    [[], {}, {"keys": []}, {"keys": [KEY_SET["keys"][0], KEY_SET["keys"][0]]}, {"keys": ["x"]}],
)
def test_an_unusable_key_set_admits_nobody(client, provider, document) -> None:
    provider.document = document
    assert client.get("/search", headers=_bearer(_token())).status_code == 503


def test_key_download_is_bounded_and_does_not_follow_redirects(monkeypatch) -> None:
    def serve(handler):
        transport = httpx.MockTransport(handler)

        def stream(method, url, **kwargs):
            assert kwargs.pop("follow_redirects") is False
            return httpx.Client(transport=transport, timeout=kwargs["timeout"]).stream(method, url)

        monkeypatch.setattr("app.middleware.sso_tokens.httpx.stream", stream)

    serve(lambda _request: httpx.Response(200, content=b"{}"))
    assert fetch_key_set(JWKS_URL) == b"{}"
    serve(lambda _request: httpx.Response(200, content=b"x" * (MAX_KEY_SET_BYTES + 1)))
    with pytest.raises(ValueError):
        fetch_key_set(JWKS_URL)
    serve(lambda _request: httpx.Response(302, headers={"location": "https://elsewhere.invalid/"}))
    with pytest.raises(ValueError):
        fetch_key_set(JWKS_URL)


def test_every_scope_route_exists_in_the_product_api() -> None:
    served = {
        (method.upper(), path)
        for path, operations in openapi_paths(product_app).items()
        for method in operations
    }
    for routes in SCOPE_ROUTES.values():
        assert routes <= served


def test_capture_through_the_product_api_names_the_agent(tmp_path, monkeypatch) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    bind_initialized_vault(monkeypatch, vault)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("VAULT_INBOX_DIR_REL", "Inbox")
    monkeypatch.setattr(capture, "_offer_question_registration_proposal", lambda **_: None)
    local = TestClient(product_app)
    monkeypatch.setattr("app.middleware.sso_tokens.fetch_key_set", Provider())
    config = tmp_path / "agent-sso.json"
    _write_config(config, channel=active_environment())
    monkeypatch.setenv(CONFIG_PATH_ENV, str(config))

    refused = local.post(
        "/api/companion/capture", json={"text": "no"}, headers=_bearer(_token())
    )
    assert refused.status_code == 403
    assert refused.headers["x-trace-id"]

    written = local.post(
        "/api/companion/capture",
        json={"text": "from the agent"},
        headers=_bearer(_token(sub="stable-subject-of-writer")),
    )
    unattributed = local.post("/api/companion/capture", json={"text": "from the owner"})
    assert (written.status_code, unattributed.status_code) == (200, 200), written.text
    events = [json.loads(line) for line in (tmp_path / "outbox.jsonl").read_text().splitlines()]
    captured = [event for event in events if event["event"] == "capture.inbox.appended"]
    assert [event["payload"].get("agent") for event in captured] == ["writer", None]


def test_an_agent_acts_for_the_role_and_is_told_apart_from_it(tmp_path, monkeypatch) -> None:
    """With a vault registry, the verified agent resolves to the delegated role (ADR-0072)."""

    from app.api.routes import active_context_selection as selections
    from tests.api.test_multi_vault_governed_writes import setup_capture

    setup_capture(tmp_path, monkeypatch)
    service = selections.build_selection_service(selections.get_selection_store())
    owner = service.derive("trusted_loopback").principal
    agent = service.derive("agent_sso_token").principal
    assert agent.principal_id == owner.principal_id
    assert (agent.principal_kind, agent.revision) == (owner.principal_kind, owner.revision)
    assert (owner.subject, agent.subject) == ("trusted_loopback", "agent_sso_token")
