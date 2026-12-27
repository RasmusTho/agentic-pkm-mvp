"""YouTube credentials are supplied at composition without changing their consumers."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import httpx
from cryptography.exceptions import InvalidTag
import pytest

from app.cli.youtube_inbox_dev import build_youtube_inbox_dev_services
from app.knowledge_acquisition import youtube_oauth as oauth
from app.knowledge_acquisition import youtube_token_store as tokens
from app.ops.host_secret_bootstrap import HOST_SECRET_RUNTIME_ENV_FILE, load_runtime_secret_values


def _host_edges(graph, root: str) -> set[str]:
    return {
        module
        for module in (f"{root}.knowledge_acquisition.youtube_oauth",
                       f"{root}.knowledge_acquisition.youtube_token_store")
        if graph.direct_import_exists(
            importer=module, imported=f"{root}.ops.host_secret_bootstrap"
        )
    }


def _token(channel: str = "synthetic-channel-a") -> tokens.StoredToken:
    return tokens.StoredToken(
        refresh_token="synthetic-refresh",
        access_token="synthetic-access",
        expires_at="2099-01-01T00:00:00+00:00",
        scopes=(oauth.SCOPE,),
        obtained_at="2026-01-01T00:00:00+00:00",
        provider_channel_id=channel,
    )


@pytest.fixture
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("PKM_ENVIRONMENT", "test")
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.delenv(tokens.PATH_ENV_VAR, raising=False)

    def no_network(*_args, **_kwargs):
        pytest.fail("credential lookup must not make network calls")

    monkeypatch.setattr(httpx.Client, "send", no_network)
    return {}


def test_youtube_host_lookup_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_environment: dict[str, str]
) -> None:
    import grimp

    graph = grimp.build_graph("app", cache_dir=None)
    assert not _host_edges(graph, "app")
    for module in (oauth, tokens):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else None
                attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
                assert name not in {"__import__", "globals", "locals"}
                assert attr != "import_module"

    # Grimp must also catch a local reverse import, including a from-list import.
    probe = tmp_path / "youtube_probe"
    for package in (probe, probe / "knowledge_acquisition", probe / "ops"):
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (probe / "ops" / "host_secret_bootstrap.py").write_text("", encoding="utf-8")
    for name in ("youtube_oauth", "youtube_token_store"):
        (probe / "knowledge_acquisition" / f"{name}.py").write_text(
            "def injected():\n    from ..ops import host_secret_bootstrap\n",
            encoding="utf-8",
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    probe_graph = grimp.build_graph("youtube_probe", cache_dir=None)
    assert _host_edges(probe_graph, "youtube_probe") == {
        "youtube_probe.knowledge_acquisition.youtube_oauth",
        "youtube_probe.knowledge_acquisition.youtube_token_store",
    }

    calls: list[str] = []

    def provider(label: str, key: str):
        def lookup(_environment):
            calls.append(label)
            return {
                oauth.CLIENT_ID_ENV: f"synthetic-client-{label}",
                oauth.CLIENT_SECRET_ENV: f"synthetic-secret-{label}",
                tokens.KEY_ENV_VAR: key,
            }
        return lookup

    # Exercise the actual CLI composition, OAuthClient and encrypted store twice
    # with different providers and the same consumer source.
    for label, key in (("first", "11" * 32), ("second", "22" * 32)):
        services = build_youtube_inbox_dev_services(
            environment={oauth.CLIENT_ID_ENV: "synthetic-ambient-client"},
            runtime_secret_lookup=provider(label, key),
        )
        client, store = services.binder._client, services.binder._store
        try:
            assert client._client_id == "synthetic-ambient-client"
            assert client._client_secret == f"synthetic-secret-{label}"
            store.put(label, _token())
            assert store.get(label) == _token()
            assert tokens.resolve_token_store_key(
                {}, runtime_secret_lookup=provider(label, key)
            ) == bytes.fromhex(key)
        finally:
            client._http.close()
    assert set(calls) == {"first", "second"}

    # Host handoff uses the existing descriptor-bound, mode-0600 reader.
    runtime = tmp_path / "runtime.env"
    runtime.write_text(
        f"{oauth.CLIENT_ID_ENV}=synthetic-file-id\n"
        f"{oauth.CLIENT_SECRET_ENV}=synthetic-file-secret\n"
        f"{tokens.KEY_ENV_VAR}={'33' * 32}\n",
        encoding="utf-8",
    )
    runtime.chmod(0o600)
    env = {HOST_SECRET_RUNTIME_ENV_FILE: str(runtime), tokens.KEY_ENV_VAR: "44" * 32}
    assert oauth.resolve_oauth_client_credentials(
        env, runtime_secret_lookup=load_runtime_secret_values
    ) == ("synthetic-file-id", "synthetic-file-secret")
    assert tokens.resolve_token_store_key(
        env, runtime_secret_lookup=load_runtime_secret_values
    ) == bytes.fromhex("44" * 32)

    services = build_youtube_inbox_dev_services(environment=env)
    client, store = services.binder._client, services.binder._store
    try:
        assert client._client_id == "synthetic-file-id"
        assert client._client_secret == "synthetic-file-secret"
        store.put("host-file-binding", _token())
        assert store.get("host-file-binding") == _token()
    finally:
        client._http.close()


def test_youtube_host_lookup_failure_boundary(
    tmp_path: Path, isolated_environment: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    runtime = tmp_path / "runtime.env"
    runtime.write_text(
        f"{oauth.CLIENT_ID_ENV}=synthetic-file-id\n"
        f"{oauth.CLIENT_SECRET_ENV}=synthetic-file-secret\n"
        f"{tokens.KEY_ENV_VAR}={'55' * 32}\n",
        encoding="utf-8",
    )
    runtime.chmod(0o644)
    env = {HOST_SECRET_RUNTIME_ENV_FILE: str(runtime)}
    with pytest.raises(oauth.OAuthClientCredentialsMissingError):
        oauth.resolve_oauth_client_credentials(env, runtime_secret_lookup=load_runtime_secret_values)
    with pytest.raises(tokens.TokenStoreKeyMissingError):
        tokens.resolve_token_store_key(env, runtime_secret_lookup=load_runtime_secret_values)

    path = tmp_path / "isolated.enc"
    valid = tokens.YouTubeTokenStore(path, environment={tokens.KEY_ENV_VAR: "55" * 32})
    valid.put("binding", _token())
    original = path.read_bytes()
    for key in ("", "not-hex", "66" * 31):
        invalid = tokens.YouTubeTokenStore(
            path, environment={}, runtime_secret_lookup=lambda _env: {tokens.KEY_ENV_VAR: key}
        )
        with pytest.raises(tokens.TokenStoreKeyMissingError):
            invalid.get("binding")
        with pytest.raises(tokens.TokenStoreKeyMissingError):
            invalid.put("binding", _token())
        assert path.read_bytes() == original

    wrong_key = tokens.YouTubeTokenStore(
        path, environment={}, runtime_secret_lookup=lambda _env: {tokens.KEY_ENV_VAR: "77" * 32}
    )
    with pytest.raises(InvalidTag):
        wrong_key.get("binding")
    assert path.read_bytes() == original

    binding = SimpleNamespace(state="connected", reason_code=None,
                              provider_channel_id="synthetic-channel-b", scopes=(oauth.SCOPE,))
    bindings = SimpleNamespace(get=lambda _id: binding)
    status = oauth.youtube_account_status("binding", binding_store=bindings, token_store=valid)
    assert status["status"] == "degraded" and status["reason_code"] == "auth_missing"
    assert path.read_bytes() == original
    assert "synthetic-file-secret" not in caplog.text
    assert "synthetic-refresh" not in caplog.text
    assert "synthetic-access" not in caplog.text
