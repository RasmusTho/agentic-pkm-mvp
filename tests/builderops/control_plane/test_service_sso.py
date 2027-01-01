"""Agent sign-in with SSO access tokens on the BuilderOps control plane (ADR-0072, #7157)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.builderops.control_plane import service
from app.builderops.control_plane.agent_sso import (
    CONFIG_FILE_ENV,
    CONFIG_SCHEMA,
    AgentSsoSignIn,
)
from app.builderops.control_plane.auth import CredentialRegistry
from app.builderops.control_plane.health import HealthService
from app.middleware.sso_tokens import contains_token
from tests.builderops.control_plane.test_service_auth import (
    _lease_payload,
    _Operational,
    _record_payload,
    _registry,
    _Store,
)

ISSUER = "https://sso.example.invalid/application/o/builderops/"
JWKS_URL = f"{ISSUER}jwks/"
AUDIENCE = "builderops"
SUBJECT = "stable-subject-of-worker"
REPOSITORY = "RasmusTho/agentic-pkm-mvp"
MANIFEST = {"Authorization": "Bearer client-token"}

_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_SET = {
    "keys": [
        {
            **jwt.algorithms.RSAAlgorithm.to_jwk(_RSA.public_key(), as_dict=True),
            "kid": "k1", "use": "sig", "alg": "RS256",
        }
    ]
}
WORKER = {
    "subject": SUBJECT,
    "id": "sso-worker",
    "principal": "agent:worker",
    "scopes": ["leases:write", "records:write"],
    "repositories": [REPOSITORY],
}


def _token(*, key=_RSA, algorithm: str = "RS256", kid: str = "k1", **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "iat": now, "exp": now + 300, **claims,
    }
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})


def _bearer(**kwargs) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(**kwargs)}"}


class Rig:
    """The real service with a manifest, an SSO list and a sign-in service that can be down."""

    def __init__(self, tmp_path: Path) -> None:
        self.up = True
        self.path = tmp_path / "agent-sso.json"
        self.list(WORKER)
        self.store = _Store()
        self.registry = CredentialRegistry(
            _registry(tmp_path).manifest_path,
            agent_sso=AgentSsoSignIn(self.path, fetch=self._fetch),
        )
        self.client = _client(self.store, self.registry)

    def _fetch(self, url: str) -> bytes:
        assert url == JWKS_URL
        if not self.up:
            raise OSError("unreachable")
        return json.dumps(KEY_SET).encode()

    def list(self, *agents: dict, **overrides) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "schema": CONFIG_SCHEMA, "issuer": ISSUER, "audience": AUDIENCE,
                    "jwks_url": JWKS_URL, "agents": list(agents), **overrides,
                }
            ),
            encoding="utf-8",
        )

    def claim(self, headers: dict[str, str], repository: str = REPOSITORY):
        payload = _lease_payload()
        payload["envelope"] = {**payload["envelope"], "repository": repository}  # type: ignore[dict-item]
        return self.client.post("/v1/leases/claim", headers=headers, json=payload)


def _client(store: _Store, registry: CredentialRegistry) -> TestClient:
    health = HealthService(store, registry, _Operational())  # type: ignore[arg-type]
    return TestClient(
        service.create_app(store=store, credentials=registry, health=health),  # type: ignore[arg-type]
        headers={"X-BuilderOps-Authority-Epoch": "1"},
    )


@pytest.fixture()
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_sso_is_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The production constructor turns SSO on only when the host names a list."""

    monkeypatch.setenv("BUILDEROPS_CREDENTIAL_MANIFEST_FILE", str(_registry(tmp_path).manifest_path))
    monkeypatch.setattr(service, "database_environment", lambda _env: {})
    monkeypatch.setattr(service, "production_store", lambda _config: _Store())
    seen: list[CredentialRegistry] = []
    monkeypatch.setattr(
        service, "create_app", lambda *, store, credentials: seen.append(credentials)
    )
    for value in (None, " ", str(tmp_path / "agent-sso.json")):
        monkeypatch.delenv(CONFIG_FILE_ENV, raising=False)
        if value is not None:
            monkeypatch.setenv(CONFIG_FILE_ENV, value)
        service.production_app()
    monkeypatch.undo()
    off, blank, on = seen
    assert off._agent_sso is None and blank._agent_sso is None and on._agent_sso is not None

    client = _client(_Store(), off)
    assert client.get("/healthz", headers=MANIFEST).status_code == 200
    refused = client.get("/healthz", headers=_bearer())
    assert (refused.status_code, refused.json()) == (
        401, {"detail": "invalid BuilderOps credential"},
    )
    assert "agent_sso" not in off.status()


def test_admitted_agent_gets_only_its_listed_scopes_and_repositories(rig: Rig) -> None:
    claims = {"scope": "outbox:write", "groups": ["admins"], "principal_kind": "human"}
    admitted = rig.claim(_bearer(**claims))
    assert admitted.status_code == 200
    assert admitted.json()["lease"]["holder"] == rig.store.last_actor == "agent:worker"

    assert rig.claim(_bearer(**claims), "RasmusTho/other").status_code == 403
    # A scope the list does not name, whatever the token claims.
    assert rig.client.get("/healthz", headers=_bearer(**claims)).status_code == 403

    status = rig.registry.status()["agent_sso"]
    assert status["usable"] and [agent["id"] for agent in status["agents"]] == ["sso-worker"]


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        (lambda: _token(sub="someone-else"), 403),
        (lambda: _token(iat=int(time.time()) - 400, exp=int(time.time()) - 100), 401),
        (lambda: _token(exp=int(time.time()) + 3600), 401),
        (lambda: _token(iss="https://other.example.invalid/"), 401),
        (lambda: _token(aud="mimer-test"), 401),
        (lambda: _token(aud=[AUDIENCE, "mimer-test"]), 401),
        (lambda: _token(key=_OTHER), 401),
        (lambda: _token(key="x" * 32, algorithm="HS256"), 401),
        (lambda: _token(kid="unknown"), 401),
        (lambda: "not.a.token", 401),
    ],
)
def test_unacceptable_tokens_are_refused_without_fallback(rig: Rig, token, expected) -> None:
    presented = token()
    before = rig.registry.status()["failures_total"]
    response = rig.claim({"Authorization": f"Bearer {presented}"})
    assert response.status_code == expected
    assert presented not in response.text
    assert rig.store.last_actor is None
    assert rig.registry.status()["failures_total"] == before + 1


@pytest.mark.parametrize(
    "change",
    [
        {"principal_kind": "human"},
        {"scopes": ["issue_delivery:approve"]},
        {"scopes": ["inquiries:approve"]},
        {"scopes": ["records:write", "owner_outcomes:confirm"]},
        # An agent may not act under a person's name, or shadow a manifest credential.
        {"principal": "owner:person"},
        {"principal": "owner:revoked"},
        {"principal": "approver:without-kind"},
        {"id": "client"},
        {"id": "revoked"},
        {"principal": "has space"},
        {"scopes": []},
        {"repositories": ["not-a-repository"]},
    ],
)
def test_sso_list_refuses_human_principals_and_grants(rig: Rig, change: dict) -> None:
    manifest = json.loads(rig.registry.manifest_path.read_text())
    person = {
        "id": "owner", "principal": "owner:person", "principal_kind": "human",
        "secret_ref": "host-secret:owner", "verifier_sha256": "a" * 64, "token_length": 40,
        "scopes": ["records:write"], "rotation_generation": 1,
    }
    manifest["credentials"] += [
        person,
        {**person, "id": "revoked", "principal": "owner:revoked", "revoked": True},
        {
            **person, "id": "approver", "principal": "approver:without-kind",
            "principal_kind": "agent", "verifier_sha256": "b" * 64,
            "scopes": ["inquiries:approve"],
        },
    ]
    rig.registry.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert rig.claim(_bearer()).status_code == 200

    rig.list({**WORKER, "subject": "first", "id": "first", "principal": "agent:first"}, WORKER)
    assert rig.claim(_bearer()).status_code == 200
    rig.list({**WORKER, **change})
    assert rig.claim(_bearer()).status_code == 503
    assert rig.registry.current_credential("sso-worker") is None
    assert rig.registry.current_credential("client").principal == "client:macbook"  # type: ignore[union-attr]
    assert rig.claim(MANIFEST).status_code == 200


def test_removed_agent_is_refused_on_next_request_and_recheck(rig: Rig) -> None:
    assert rig.claim(_bearer()).status_code == 200
    assert rig.registry.current_credential("sso-worker").principal == "agent:worker"  # type: ignore[union-attr]
    rig.up = False  # revocation does not depend on the sign-in service
    rig.list()
    assert rig.claim(_bearer()).status_code == 403
    assert rig.registry.current_credential("sso-worker") is None


def test_manifest_credentials_work_during_an_sso_outage(rig: Rig) -> None:
    rig.up = False
    assert rig.claim(_bearer()).status_code == 503
    assert rig.claim(MANIFEST).status_code == 200

    rig.up = True
    for broken in ("{", "[" * 200_000):
        rig.path.write_text(broken, encoding="utf-8")
        assert rig.claim(_bearer()).status_code == 503
        assert rig.claim(MANIFEST).status_code == 200
        assert rig.registry.current_credential("client") is not None
    rig.list(WORKER, {**WORKER, "id": "second", "principal": "agent:second"})  # one subject twice
    assert rig.claim(_bearer()).status_code == 503
    assert rig.registry.status()["agent_sso"] == {"usable": False, "agents": []}

    rig.path.unlink()
    assert rig.claim(_bearer()).status_code == 503
    assert rig.claim(MANIFEST).status_code == 200


def test_a_hanging_sso_service_delays_no_manifest_credential(tmp_path: Path) -> None:
    """More waiting agents than request threads, while the key download hangs."""

    release, started = threading.Event(), threading.Event()

    def hang(_url: str) -> bytes:
        started.set()
        release.wait(60)
        return json.dumps(KEY_SET).encode()

    rig = Rig(tmp_path)
    registry = CredentialRegistry(
        rig.registry.manifest_path, agent_sso=AgentSsoSignIn(rig.path, fetch=hang)
    )
    app = _client(rig.store, registry).app

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://builderops") as http:
            stuck = [
                asyncio.create_task(http.get("/healthz", headers=_bearer())) for _ in range(60)
            ]
            try:
                while not started.is_set():
                    await asyncio.sleep(0.01)
                answer = await asyncio.wait_for(http.get("/healthz", headers=MANIFEST), timeout=3)
                assert answer.status_code == 200
                assert not all(task.done() for task in stuck)
            finally:
                release.set()
                await asyncio.gather(*stuck)

    asyncio.run(scenario())


def test_sso_token_cannot_enter_durable_content(rig: Rig, tmp_path: Path) -> None:
    token = _token()
    for text in (token, f"used Bearer={token}&x", f"glued{token}", f"a.{token}.b"):
        for payload in ({"summary": text}, {"nested": [{"note": text}]}, {text: "as a key"}):
            response = rig.client.post("/v1/records", headers=_bearer(), json=_record_payload(payload))
            assert response.status_code in {400, 422}, payload
            assert token not in response.text
    ordinary = "See app.api.agent_sso and docs/adr/ADR-0072.md. Version 1.2.3 is out."
    assert not contains_token(ordinary)
    accepted = rig.client.post(
        "/v1/records", headers=_bearer(), json=_record_payload({"summary": ordinary})
    )
    assert accepted.status_code == 200


def test_tokens_are_never_logged(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    good, bad = _token(), _token(key=_OTHER)
    rig.claim({"Authorization": f"Bearer {good}"})
    rig.claim({"Authorization": f"Bearer {bad}"})
    assert "outcome=admitted agent=sso-worker" in caplog.text
    assert "outcome=refused" in caplog.text
    for part in (*good.split("."), bad.split(".")[2], SUBJECT):
        assert part not in caplog.text
