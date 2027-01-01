"""SSO mode of the remote MCP server (ADR-0072 section 7, #7158)."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

pytest.importorskip("mcp")
pytest.importorskip("mimer_mcp_sidecar")

from fastapi.testclient import TestClient  # noqa: E402

from app.remote_mcp import entrypoint  # noqa: E402
from app.remote_mcp.grant import issue_grant, revoke_grant  # noqa: E402
from app.remote_mcp.oauth import (  # noqa: E402
    AuthorizationServer,
    load_config,
    main as oauth_main,
    provision,
)
from app.remote_mcp.oauth_http import surface_app  # noqa: E402
from app.remote_mcp.sso import SsoResourceServer  # noqa: E402

PUBLIC = "https://mimer.example.ts.net"
RESOURCE = f"{PUBLIC}/mcp"
PROVIDER = "https://sso.example.invalid/application/o/mimer-remote-dev/"
SETTING = {
    "issuer": PROVIDER,
    "jwks_url": f"{PROVIDER}jwks/",
    "audience": "mimer-remote-dev",
    "owner_subject": "stable-subject-of-owner",
}
OWNER_PAGE = {"Tailscale-User-Login": "owner@example.invalid"}
#: Every route of the embedded server except the document that both modes serve.
EMBEDDED_ROUTES = (
    ("GET", "/.well-known/oauth-authorization-server"),
    ("POST", "/oauth/token"),
)
CONSENT_ROUTES = (("GET", "/oauth/authorize"), ("POST", "/oauth/authorize/decision"))

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_FOREIGN_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _key_set() -> bytes:
    public = jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
    return json.dumps({"keys": [{**public, "kid": "k1", "use": "sig", "alg": "RS256"}]}).encode()


def _token(*, key=_KEY, **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": SETTING["issuer"],
        "aud": SETTING["audience"],
        "sub": SETTING["owner_subject"],
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": "k1"})


class Host:
    """The files on the channel host, and the processes started from them."""

    def __init__(self, tmp_path: Path) -> None:
        self.config = tmp_path / "oauth.json"
        self.store = tmp_path / "oauth.sqlite3"
        self.grant = tmp_path / "grant.json"
        self.provider_up = True
        issue_grant(self.grant, vault_binding_id="b1", tools=["mimer.health"], days=1)
        provision(
            self.config,
            issuer=PUBLIC,
            resource=RESOURCE,
            authorization_origin=f"{PUBLIC}:8443",
            owner_login=OWNER_PAGE["Tailscale-User-Login"],
            store_path=self.store,
            grant_path=self.grant,
        )

    def cli(self, *args: str) -> int:
        command, *rest = args
        return oauth_main([command, "--config", str(self.config), *rest])

    def use_sso(self, expected: int = 0) -> None:
        flags = [
            item
            for name, value in SETTING.items()
            for item in (f"--{name.replace('_', '-')}", value)
        ]
        assert self.cli("use-sso", *flags) == expected

    def provision_again(self, handover: Path, origin: str = f"{PUBLIC}:8443") -> int:
        flags = {
            "--handover-out": handover,
            "--issuer": PUBLIC,
            "--resource": RESOURCE,
            "--authorization-origin": origin,
            "--owner-login": OWNER_PAGE["Tailscale-User-Login"],
            "--store-path": self.store,
            "--grant-path": self.grant,
        }
        return self.cli("provision", *(str(item) for pair in flags.items() for item in pair))

    def edit(self, change) -> None:
        raw = json.loads(self.config.read_text())
        change(raw)
        self.config.write_text(json.dumps(raw))

    def _fetch(self, url: str) -> bytes:
        assert url == SETTING["jwks_url"]
        if not self.provider_up:
            raise OSError("unreachable")
        return _key_set()

    def start(self) -> TestClient:
        """The public listener, in whichever mode the files select."""

        server = entrypoint.authorization(load_config(self.config), self.config)
        if isinstance(server, SsoResourceServer):
            server = SsoResourceServer(server.config, fetch=self._fetch)
        runtime = httpx.Client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
            base_url="http://remote-ingress",
        )
        return TestClient(entrypoint.build_app(server, runtime), base_url=PUBLIC)

    def consent(self) -> TestClient:
        app = surface_app("tailnet", load_config(self.config), self.config)
        return TestClient(app, base_url=f"{PUBLIC}:8443")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def _list_tools(client: TestClient, token: str | None) -> httpx.Response:
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    return client.post("/mcp", json=body, headers=headers)


def _seed_embedded_token(host: Host) -> str:
    """An access token the embedded server issued earlier, written as it stores them."""

    server = AuthorizationServer(load_config(host.config))
    with server.store.transaction() as db:
        issued = server._issue_pair(
            db,
            client_id=server.config.client_id,
            grant=server._live_grant(),
            family_id="family",
            refresh_expires_at=time.time() + 3600,
        )
    return str(issued["access_token"])


def test_embedded_server_is_the_default(host):
    token = _seed_embedded_token(host)
    with host.start() as client:
        listed = _list_tools(client, token)
        assert [tool["name"] for tool in listed.json()["result"]["tools"]] == ["mimer.health"]
        metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert metadata["authorization_servers"] == [PUBLIC]
        assert _list_tools(client, _token()).status_code == 401  # SSO is unknown here
        for method, route in EMBEDDED_ROUTES:
            assert client.request(method, route).status_code != 404, route
    for method, route in CONSENT_ROUTES:
        assert host.consent().request(method, route, headers=OWNER_PAGE).status_code != 404, route


def test_sso_mode_points_to_sso_and_serves_no_embedded_oauth_routes(host):
    host.use_sso()
    with host.start() as client:
        refused = _list_tools(client, None)
        assert refused.status_code == 401
        challenge = refused.headers["www-authenticate"]
        metadata_url = challenge.split('resource_metadata="', 1)[1].split('"', 1)[0]
        assert client.get(metadata_url).json() == {
            "resource": RESOURCE,
            "authorization_servers": [PROVIDER],
            "bearer_methods_supported": ["header"],
        }
        for method, route in (*EMBEDDED_ROUTES, *CONSENT_ROUTES):
            assert client.request(method, route).status_code == 404, route
    for surface in ("public", "tailnet"):
        app = surface_app(surface, load_config(host.config), host.config)
        with TestClient(app, base_url=f"{PUBLIC}:8443") as listener:
            for method, route in (*EMBEDDED_ROUTES, *CONSENT_ROUTES):
                assert listener.request(method, route, headers=OWNER_PAGE).status_code == 404


def test_only_the_owner_token_for_this_connector_is_accepted(host, caplog):
    embedded = _seed_embedded_token(host)
    host.use_sso()
    refused = {
        "another provider": (401, _token(iss="https://sso.example.invalid/application/o/other/")),
        "another provider's key": (401, _token(key=_FOREIGN_KEY)),
        "another channel": (401, _token(aud="mimer-remote-prod")),
        "also for another service": (401, _token(aud=[SETTING["audience"], "other"])),
        "expired": (401, _token(iat=int(time.time()) - 900, exp=int(time.time()) - 600)),
        "too long-lived": (401, _token(exp=int(time.time()) + 3600)),
        "an ordinary agent": (403, _token(sub="stable-subject-of-agent")),
        "the embedded server": (401, embedded),
    }
    with caplog.at_level(logging.INFO), host.start() as client:
        accepted = _list_tools(client, _token())
        assert [tool["name"] for tool in accepted.json()["result"]["tools"]] == ["mimer.health"]
        for caller, (status, token) in refused.items():
            response = _list_tools(client, token)
            assert response.status_code == status, caller
            # Only a bad token is answered with an invitation to sign in again.
            assert ("www-authenticate" in response.headers) is (status == 401), caller
    assert "outcome=subject_not_owner" in caplog.text
    for _status, token in refused.values():
        assert token not in caplog.text
    assert "stable-subject" not in caplog.text


def test_grant_revocation_stops_the_next_sso_request(host):
    host.use_sso()
    token = _token()
    with host.start() as client:
        assert _list_tools(client, token).status_code == 200
        revoke_grant(host.grant)
        stopped = _list_tools(client, token)
        assert (stopped.status_code, stopped.json()) == (403, {"error": "access_denied"})
        # A caller who is not the owner is not told anything about the grant.
        assert _list_tools(client, "not-a-token").status_code == 401
        host.grant.write_text("{not json")
        assert _list_tools(client, token).status_code == 503


def test_sso_outage_refuses_without_an_invitation_to_sign_in_again(host):
    host.use_sso()
    host.provider_up = False
    with host.start() as client:
        response = _list_tools(client, _token())
        assert response.status_code == 503
        assert response.headers["retry-after"] == "60"
        assert "www-authenticate" not in response.headers


@pytest.mark.parametrize(
    "change",
    [
        *(lambda raw, name=name: raw["sso"].pop(name) for name in SETTING),
        *(lambda raw, name=name: raw["sso"].update({name: " "}) for name in SETTING),
        lambda raw: raw["sso"].update(issuer="http://sso.example.invalid/"),
        lambda raw: raw["sso"].update(agents=[]),
        lambda raw: raw.update(sso=None),
        lambda raw: raw.update(sso={}),
        lambda raw: raw.pop("sso"),
        lambda raw: raw.update(schema="mimer_remote_oauth.v1"),
    ],
)
def test_incomplete_sso_setting_refuses_startup(host, monkeypatch, change):
    host.use_sso()
    started = []
    monkeypatch.setattr("uvicorn.run", lambda *_a, **_k: started.append(True))
    monkeypatch.setattr(entrypoint, "quiet_library_diagnostics", lambda: None)
    credential = host.grant.with_name("credential")
    credential.write_text("remote-credential")
    credential.chmod(0o600)
    monkeypatch.setattr(entrypoint, "ingress_client", lambda *_args: httpx.Client())
    flags = ["--ingress-uds", "/run/ingress.sock", "--credential-file", str(credential)]
    argv = ["--oauth-config", str(host.config), *flags, "--port", "18080"]
    assert entrypoint.main(argv) == 0 and started == [True]  # the complete setting starts

    host.edit(change)
    with pytest.raises(SystemExit) as stopped:
        entrypoint.main(argv)
    assert stopped.value.code != 0 and started == [True]
    with pytest.raises(ValueError):
        surface_app("tailnet", load_config(host.config), host.config)
    assert not host.store.exists()  # the embedded server was not started instead


def test_switching_back_preserves_embedded_records(host, capsys):
    token = _seed_embedded_token(host)
    before = json.loads(host.config.read_text())
    records = host.store.read_bytes()

    host.use_sso()
    with host.start() as client:
        assert _list_tools(client, token).status_code == 401
        assert _list_tools(client, _token()).status_code == 200
    assert host.store.read_bytes() == records

    assert host.cli("use-embedded") == 0
    assert json.loads(host.config.read_text()) == before
    with host.start() as client:
        assert _list_tools(client, token).status_code == 200
        assert _list_tools(client, _token()).status_code == 401


def test_owner_commands_never_drop_the_sso_setting(host, tmp_path, capsys):
    host.use_sso()
    assert host.cli("rotate-secret", "--handover-out", str(tmp_path / "rotated")) == 0
    assert load_config(host.config).sso is not None

    current = host.config.read_text()
    assert host.provision_again(tmp_path / "handover") == 2
    assert "use-embedded" in capsys.readouterr().err
    assert host.config.read_text() == current


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text[: len(text) // 2],
        lambda text: "",
        lambda text: "[]",
        lambda text: json.dumps({k: v for k, v in json.loads(text).items() if k != "sso"}),
        lambda text: text.replace("mimer_remote_oauth.v2", "mimer_remote_oauth.v1"),
        lambda text: text.replace(SETTING["owner_subject"], ""),
    ],
    ids=["truncated", "empty", "other-document", "setting-lost", "old-schema", "incomplete-setting"],
)
def test_provision_refuses_a_config_it_cannot_read(host, tmp_path, capsys, damage):
    host.use_sso()
    damaged = damage(host.config.read_text())
    host.config.write_text(damaged)
    handover = tmp_path / "handover"
    assert host.provision_again(handover) == 2
    assert "refused:" in capsys.readouterr().err
    assert host.config.read_text() == damaged and not handover.exists()


@pytest.mark.parametrize("origin", ["http://mimer.example.ts.net:8443", PUBLIC])
def test_mistyped_provision_changes_nothing_and_can_be_corrected(host, tmp_path, origin):
    current = host.config.read_text()
    assert host.provision_again(tmp_path / "handover", origin) == 2
    assert host.config.read_text() == current
    host.config.unlink()
    assert host.provision_again(tmp_path / "handover", origin) == 2
    assert not host.config.exists()
    assert host.provision_again(tmp_path / "handover") == 0


def test_mode_commands_refuse_a_non_text_path(host):
    host.edit(lambda raw: raw.update(store_path=5))
    broken = host.config.read_text()
    host.use_sso(expected=2)
    assert host.cli("use-embedded") == 2
    assert host.config.read_text() == broken


def test_provision_still_replaces_a_valid_embedded_config(host, tmp_path):
    before = load_config(host.config)
    assert host.provision_again(tmp_path / "handover") == 0
    after = load_config(host.config)
    assert after.sso is None and after.client_secret_sha256 != before.client_secret_sha256
    host.config.unlink()
    assert host.provision_again(tmp_path / "second-handover") == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda raw: raw["sso"].pop("owner_subject"),
        lambda raw: raw["sso"].update(jwks_url="http://sso.example.invalid/jwks/"),
        lambda raw: raw.update(sso=None),
        lambda raw: raw.pop("sso"),
        lambda raw: raw.update(schema="mimer_remote_oauth.v1"),
    ],
)
def test_mode_commands_repair_an_incomplete_sso_setting(host, capsys, change):
    embedded = json.loads(host.config.read_text())
    host.use_sso()
    complete = json.loads(host.config.read_text())

    host.edit(change)
    host.use_sso()
    assert json.loads(host.config.read_text()) == complete
    host.edit(change)
    assert host.cli("use-embedded") == 0
    assert json.loads(host.config.read_text()) == embedded

    # Only the SSO setting is repaired: any other broken field is still refused.
    host.use_sso()
    host.edit(change)
    host.edit(lambda raw: raw.update(owner_login=""))
    broken = host.config.read_text()
    host.use_sso(expected=2)
    assert host.cli("use-embedded") == 2
    assert host.config.read_text() == broken
    assert SETTING["owner_subject"] not in capsys.readouterr().err
