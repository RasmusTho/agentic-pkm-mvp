from __future__ import annotations

import asyncio
import json
import inspect
import math
from pathlib import Path
from types import SimpleNamespace
import threading
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.model_access.adapter_factory import ModelAccessAdapterFactory
from app.model_access.codex_executor_service import (
    create_codex_executor_app,
    main,
    require_loopback_bind_host,
    serve_executor,
)
from app.model_access.ollama_http import OllamaHttpAdapter, OllamaHttpCatalogModel


class FakeCodexExecutor:
    def __init__(self, response_text: str = "codex result") -> None:
        self.calls: list[dict[str, Any]] = []
        self.preflight_calls: list[dict[str, Any]] = []
        self.catalog_calls = 0
        self.response_text = response_text

    def preflight(self, **kwargs: Any) -> SimpleNamespace:
        self.preflight_calls.append(kwargs)
        return SimpleNamespace(
            cli_version="codex-cli-test",
            authentication_status="chatgpt_subscription",
        )

    def execute(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(response_text=self.response_text)

    def list_catalog_models(self) -> list[dict[str, Any]]:
        self.catalog_calls += 1
        return [
            {
                "model": "gpt-6-luna",
                "hidden": False,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "low"},
                    {"reasoningEffort": "xhigh"},
                ],
            },
            {
                "model": "gpt-5.6-luna",
                "hidden": False,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "low"},
                    {"reasoningEffort": "xhigh"},
                ],
            },
        ]


class FakeOllamaAdapter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.preflight_calls: list[dict[str, Any]] = []

    def preflight(self, **kwargs: Any) -> SimpleNamespace:
        self.preflight_calls.append(kwargs)
        return SimpleNamespace(model=kwargs["model"])

    def complete(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "ollama result"

    def list_models(self) -> tuple[OllamaHttpCatalogModel, ...]:
        return (OllamaHttpCatalogModel("llama3.1:8b", None),)


def _factory() -> ModelAccessAdapterFactory:
    root = Path(__file__).resolve().parents[2]
    return ModelAccessAdapterFactory.from_declared_sources(
        adapters_path=root / "docs/settings/models/adapters.yaml",
        provider_census_path=root / "docs/settings/models/providers.yaml",
    )


def _app(
    codex: FakeCodexExecutor | None = None,
    ollama: FakeOllamaAdapter | None = None,
    *,
    max_request_bytes: int = 256_000,
    max_output_bytes: int = 512_000,
):
    codex = codex or FakeCodexExecutor()
    ollama = ollama or FakeOllamaAdapter()
    app = create_codex_executor_app(
        codex_executor=codex,  # type: ignore[arg-type]
        ollama_adapter=ollama,  # type: ignore[arg-type]
        adapter_factory=_factory(),
        max_request_bytes=max_request_bytes,
        max_output_bytes=max_output_bytes,
    )
    return app, codex, ollama


def _payload(transport_id: str = "codex_cli") -> dict[str, Any]:
    is_codex = transport_id == "codex_cli"
    return {
        "route": {
            "provider": "openai" if is_codex else "ollama",
            "model": "gpt-5.6-luna" if is_codex else "llama3.1:8b",
            "transport_id": transport_id,
        },
        "reasoning_effort": "low" if is_codex else None,
        "capability_intent": {
            "structured_output": False,
            "native_tools": False,
            "literal_system_role_required": False,
            "max_output_tokens_required": False,
        },
        "trusted_instructions": "Keep the response concise.",
        "user_input": "Return the configured route result.",
        "output_schema": None,
        "max_output_tokens": None,
    }


def test_main_starts_without_ollama_or_tailscale_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    module = importlib.import_module("app.model_access.codex_executor_service")
    factory = _factory()
    captured: dict[str, Any] = {}
    monkeypatch.setenv("CODEX_CLI_SAFE_PROFILE_PATH", "/tmp/codex-safe-profile.json")
    monkeypatch.delenv("MODEL_ACCESS_OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("MODEL_ACCESS_SERVE_CAPABILITY_NAME", raising=False)
    monkeypatch.setattr(
        module.ModelAccessAdapterFactory,
        "from_declared_sources",
        lambda **_kwargs: factory,
    )
    monkeypatch.setattr(
        factory,
        "create_codex_cli_executor",
        lambda **_kwargs: FakeCodexExecutor(),
    )

    def create_app(**kwargs: Any) -> object:
        captured["ollama_adapter"] = kwargs["ollama_adapter"]
        captured["provider_api_adapter"] = kwargs["provider_api_adapter"]
        return object()

    monkeypatch.setattr(module, "create_codex_executor_app", create_app)
    monkeypatch.setattr(
        module, "serve_executor", lambda app, *, host, port: captured.update(
            app=app, host=host, port=port
        )
    )
    main()

    assert captured["ollama_adapter"] is None
    assert captured["host"] == "127.0.0.1"
    captured["provider_api_adapter"].close()


def test_module_entrypoint_refuses_to_start_without_host_composition() -> None:
    import runpy

    module_path = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "model_access"
        / "codex_executor_service.py"
    )
    with pytest.raises(SystemExit, match="scripts/start_model_access_executor\\.sh"):
        runpy.run_path(str(module_path), run_name="__main__")


def test_main_aligns_ollama_timeout_with_product_execution_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from app.model_access.codex_remote_transport import CodexRemoteTransport
    from app.model_access.executor_network_policy import ExecutorNetworkPathRouter

    module = importlib.import_module("app.model_access.codex_executor_service")
    factory = _factory()
    captured: dict[str, Any] = {}
    monkeypatch.setenv("CODEX_CLI_SAFE_PROFILE_PATH", "/tmp/codex-safe-profile.json")
    monkeypatch.setenv("MODEL_ACCESS_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        module.ModelAccessAdapterFactory, "from_declared_sources", lambda **_kwargs: factory
    )
    monkeypatch.setattr(
        factory, "create_codex_cli_executor", lambda **_kwargs: FakeCodexExecutor()
    )

    def capture_app(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(module, "create_codex_executor_app", capture_app)
    monkeypatch.setattr(module, "serve_executor", lambda *_args, **_kwargs: None)
    main()
    try:
        # Inspect the real adapter's HTTPX bounds, not just constructor arguments.
        timeout = captured["ollama_adapter"]._client.timeout
        for caller in (CodexRemoteTransport, ExecutorNetworkPathRouter):
            product_window = inspect.signature(caller).parameters["timeout_seconds"].default
            for phase in (timeout.connect, timeout.read, timeout.write, timeout.pool):
                assert phase is not None and math.isfinite(phase)
                assert phase >= product_window > 120
    finally:
        captured["ollama_adapter"].close()
        captured["provider_api_adapter"].close()


def _preflight_payload(transport_id: str = "codex_cli") -> dict[str, Any]:
    request = _payload(transport_id)
    return {
        "route": request["route"],
        "reasoning_effort": request["reasoning_effort"],
        "capability_intent": request["capability_intent"],
    }


@pytest.mark.parametrize("transport_id", ["codex_cli", "ollama_http"])
def test_complete_dispatches_one_declared_transport(transport_id: str) -> None:
    app, codex, ollama = _app()
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/complete", json=_payload(transport_id)
        )

    assert response.status_code == 200
    assert "dispatched_reasoning_effort" not in response.json()
    body = response.json()
    assert body["route"]["provider"] == _payload(transport_id)["route"]["provider"]
    assert body["route"]["model"] == _payload(transport_id)["route"]["model"]
    assert body["route"]["transport_id"] == transport_id
    assert body["route"]["catalog_snapshot_hash"].startswith("sha256:")
    assert body["content"] == ("codex result" if transport_id == "codex_cli" else "ollama result")
    assert len(codex.calls) == (1 if transport_id == "codex_cli" else 0)
    assert len(ollama.calls) == (1 if transport_id == "ollama_http" else 0)


@pytest.mark.parametrize("transport_id", ["codex_cli", "ollama_http"])
def test_preflight_probes_exact_declared_route_without_completion(
    transport_id: str,
) -> None:
    app, codex, ollama = _app()
    payload = _preflight_payload(transport_id)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/preflight",
            json=payload,
        )

    assert response.status_code == 200
    assert response.json()["route"]["provider"] == payload["route"]["provider"]
    assert response.json()["route"]["model"] == payload["route"]["model"]
    assert response.json()["route"]["transport_id"] == transport_id
    assert response.json()["route"]["catalog_snapshot_hash"].startswith("sha256:")
    assert response.json()["preflight_status"] == "passed"
    assert codex.preflight_calls == (
        [{"model": "gpt-5.6-luna", "reasoning_effort": "low"}]
        if transport_id == "codex_cli"
        else []
    )
    assert ollama.preflight_calls == (
        [{"model": "llama3.1:8b"}] if transport_id == "ollama_http" else []
    )
    assert codex.calls == []
    assert ollama.calls == []


def test_bounded_actions_do_not_require_tailscale_headers() -> None:
    app, codex, ollama = _app()
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        preflight = client.post("/v1/preflight", json=_preflight_payload())
        completion = client.post("/v1/complete", json=_payload())

    assert preflight.status_code == completion.status_code == 200
    assert len(codex.preflight_calls) == 1
    assert len(codex.calls) == 1
    assert ollama.preflight_calls == []
    assert ollama.calls == []


def test_preflight_rejects_completion_fields() -> None:
    app, codex, ollama = _app()
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        with_extra_field = client.post(
            "/v1/preflight",
            json={**_preflight_payload(), "user_input": "must not be accepted"},
        )

    assert with_extra_field.status_code == 422
    assert codex.preflight_calls == []
    assert ollama.preflight_calls == []
    assert codex.calls == []
    assert ollama.calls == []


def test_preflight_rejects_native_tools_before_ollama_probe() -> None:
    app, codex, ollama = _app()
    payload = _preflight_payload("ollama_http")
    payload["capability_intent"]["native_tools"] = True
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/preflight",
            json=payload,
        )

    assert response.status_code == 422
    assert response.json() == {"error": {"code": "native_tools_unavailable"}}
    assert ollama.preflight_calls == []
    assert codex.preflight_calls == []
    assert ollama.calls == []
    assert codex.calls == []


def test_catalog_operation_never_calls_a_model() -> None:
    app, codex, ollama = _app()
    payload = {"transport_id": "codex_cli"}
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        allowed = client.post("/v1/catalog", json=payload)
        extra_field = client.post(
            "/v1/catalog",
            json={**payload, "endpoint": "https://must-not-be-caller-selected"},
        )

    assert allowed.status_code == 200
    snapshot = allowed.json()["snapshot"]
    assert snapshot["transport_id"] == "codex_cli"
    assert snapshot["models"][0]["model"] == "gpt-5.6-luna"
    assert snapshot["snapshot_hash"].startswith("sha256:")
    assert extra_field.status_code == 422
    assert codex.catalog_calls == 1
    assert codex.calls == []
    assert ollama.calls == []


@pytest.mark.parametrize("transport_id", ["codex_cli", "ollama_http"])
def test_exact_route_rejects_fabricated_catalog_provenance_before_dispatch(
    transport_id: str,
) -> None:
    app, codex, ollama = _app()
    payload = _payload(transport_id)
    payload["route"]["catalog_snapshot_ref"] = "catalog.unrelated"
    payload["route"]["catalog_snapshot_hash"] = "sha256:" + "f" * 64
    preflight_payload = _preflight_payload(transport_id)
    preflight_payload["route"]["catalog_snapshot_ref"] = "catalog.unrelated"
    preflight_payload["route"]["catalog_snapshot_hash"] = "sha256:" + "f" * 64
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        preflight = client.post(
            "/v1/preflight", json=preflight_payload
        )
        completion = client.post("/v1/complete", json=payload)

    assert preflight.status_code == 409
    assert preflight.json() == {"error": {"code": "catalog_snapshot_mismatch"}}
    assert completion.status_code == 409
    assert completion.json() == {"error": {"code": "catalog_snapshot_mismatch"}}
    assert codex.calls == []
    assert ollama.calls == []


def test_legacy_exact_route_cannot_select_a_provider_api_harness() -> None:
    app, codex, ollama = _app()
    payload = _payload("codex_cli")
    payload["route"]["transport_id"] = "openai_api"
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post("/v1/complete", json=payload)

    assert response.status_code == 422
    assert response.json() == {"error": {"code": "product_route_required"}}
    assert codex.calls == []
    assert ollama.calls == []


def test_product_api_resolves_transport_and_snapshot_on_host() -> None:
    factory = _factory()
    codex = FakeCodexExecutor()
    ollama = FakeOllamaAdapter()
    app = create_codex_executor_app(
        codex_executor=codex,  # type: ignore[arg-type]
        ollama_adapter=ollama,  # type: ignore[arg-type]
        adapter_factory=factory,
    )
    request = {
        "provider": "openai",
        "model": "gpt-6-luna",
        "reasoning_effort": "low",
        "capability_intent": {},
        "trusted_instructions": "Keep it concise.",
        "user_input": "Say hello.",
    }
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        catalog = client.post(
            "/v1/product/catalog",
            json={"provider": "openai", "model": "gpt-6-luna"},
        )
        preflight = client.post(
            "/v1/product/preflight",
            json={key: value for key, value in request.items() if key not in {"trusted_instructions", "user_input"}},
        )
        completion = client.post("/v1/product/complete", json=request)
        caller_selects_transport = client.post(
            "/v1/product/complete",
            json={**request, "transport_id": "openai_api"},
        )

    assert catalog.status_code == 200
    assert catalog.json()["snapshot"]["transport_id"] == "codex_cli"
    assert preflight.status_code == 200
    assert completion.status_code == 200
    route = completion.json()["route"]
    assert route["provider"] == "openai"
    assert route["model"] == "gpt-6-luna"
    assert route["transport_id"] == "codex_cli"
    assert route["catalog_snapshot_ref"] == "catalog.openai_codex_cli"
    assert route["catalog_snapshot_hash"] == catalog.json()["snapshot"]["snapshot_hash"]
    assert caller_selects_transport.status_code == 422
    assert caller_selects_transport.json() == {"error": {"code": "invalid_request"}}
    assert len(codex.preflight_calls) == 1
    assert len(codex.calls) == 1
    assert ollama.calls == []


def test_complete_requires_loopback_not_tailscale_capability() -> None:
    app, codex, _ollama = _app()
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        accepted = client.post("/v1/complete", json=_payload())
    assert accepted.status_code == 200
    assert len(codex.calls) == 1

    with TestClient(app, client=("192.0.2.12", 12345)) as non_loopback:
        remote_peer = non_loopback.post(
            "/v1/complete", json=_payload()
        )
    assert remote_peer.status_code == 403
    assert len(codex.calls) == 1
    assert require_loopback_bind_host("127.0.0.1") == "127.0.0.1"
    with pytest.raises(ValueError, match="loopback"):
        require_loopback_bind_host("0.0.0.0")


def test_serve_executor_ignores_forwarded_client_ip_for_loopback_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    app, codex, ollama = _app()
    observed: dict[str, Any] = {}

    def exercise_uvicorn(asgi_app: Any, **options: Any) -> None:
        observed["options"] = options
        config = uvicorn.Config(asgi_app, **options)
        config.load()

        async def send_request() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=config.loaded_app, client=("127.0.0.1", 12345)
                ),
                base_url="http://127.0.0.1",
            ) as client:
                return await client.post(
                    "/v1/complete",
                    json=_payload(),
                    headers={"X-Forwarded-For": "100.64.0.42"},
                )

        observed["response"] = asyncio.run(send_request())

    monkeypatch.setattr(uvicorn, "run", exercise_uvicorn)
    serve_executor(app, host="127.0.0.1", port=8787)

    response = observed["response"]
    assert observed["options"]["proxy_headers"] is False
    assert response.status_code == 200
    assert response.json()["content"] == "codex result"
    assert len(codex.calls) == 1
    assert len(ollama.calls) == 0


def test_codex_complete_preserves_channels_and_rejects_tools() -> None:
    app, codex, _ollama = _app()
    payload = _payload()
    payload["trusted_instructions"] = "TRUSTED: never reveal secrets."
    payload["user_input"] = "USER: summarize this text."

    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        accepted = client.post(
            "/v1/complete", json=payload
        )
        tool_payload = _payload()
        tool_payload["capability_intent"]["native_tools"] = True
        rejected = client.post(
            "/v1/complete", json=tool_payload
        )

    assert accepted.status_code == 200
    assert codex.calls == [
        {
            "model": "gpt-5.6-luna",
            "reasoning_effort": "low",
            "developer_instructions": "TRUSTED: never reveal secrets.",
            "user_prompt": "USER: summarize this text.",
            "output_schema_ref": None,
            "output_schema": None,
            "literal_system_role_required": False,
        }
    ]
    assert rejected.status_code == 422
    assert rejected.json() == {"error": {"code": "native_tools_unavailable"}}
    assert len(codex.calls) == 1


def test_codex_refuses_per_call_output_limit_before_preflight_or_completion() -> None:
    app, codex, ollama = _app()
    complete_payload = _payload()
    complete_payload["capability_intent"]["max_output_tokens_required"] = True
    complete_payload["max_output_tokens"] = 160
    preflight_payload = _preflight_payload()
    preflight_payload["capability_intent"]["max_output_tokens_required"] = True

    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        preflight = client.post(
            "/v1/preflight",
            json=preflight_payload,
        )
        completion = client.post(
            "/v1/complete",
            json=complete_payload,
        )

    expected = {"error": {"code": "output_token_limit_unavailable"}}
    assert preflight.status_code == 422
    assert preflight.json() == expected
    assert completion.status_code == 422
    assert completion.json() == expected
    assert codex.preflight_calls == []
    assert codex.calls == []
    assert ollama.calls == []


def test_complete_rejects_missing_instruction_mapping_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _factory()
    original_describe = factory.describe

    def describe_without_mapping(
        adapter_id: str, *, provider: str, model: str
    ):
        return original_describe(
            adapter_id, provider=provider, model=model
        ).model_copy(update={"trusted_instruction_mapping": None})

    monkeypatch.setattr(factory, "describe", describe_without_mapping)
    codex = FakeCodexExecutor()
    ollama = FakeOllamaAdapter()
    app = create_codex_executor_app(
        codex_executor=codex,  # type: ignore[arg-type]
        ollama_adapter=ollama,  # type: ignore[arg-type]
        adapter_factory=factory,
    )
    payload = _payload()

    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/complete", json=payload
        )

    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "trusted_instruction_mapping_unavailable"}
    }
    assert codex.calls == []
    assert ollama.calls == []


def test_codex_structured_output_accepts_an_empty_json_schema() -> None:
    app, codex, _ollama = _app()
    payload = _payload()
    payload["capability_intent"]["structured_output"] = True
    payload["output_schema"] = {}

    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/complete", json=payload
        )

    assert response.status_code == 200
    assert codex.calls[0]["output_schema_ref"] == "model-access.complete.inline.v1"
    assert codex.calls[0]["output_schema"] == {}


def test_complete_rejects_request_control_fields_and_oversized_body() -> None:
    app, codex, _ollama = _app(max_request_bytes=1_024)
    payload = _payload()
    payload["argv"] = ["codex", "--dangerous"]
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        unknown = client.post(
            "/v1/complete", json=payload
        )
        oversized = client.post(
            "/v1/complete",
            json={**_payload(), "user_input": "x" * 4_096},
        )
    assert unknown.status_code == 422
    assert unknown.json() == {"error": {"code": "invalid_request"}}
    assert oversized.status_code == 413
    assert len(codex.calls) == 0


def test_complete_rejects_oversized_adapter_output_after_one_dispatch() -> None:
    app, codex, ollama = _app(
        FakeCodexExecutor(response_text="four"), max_output_bytes=3
    )
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/complete", json=_payload()
        )

    assert response.status_code == 502
    assert response.json() == {"error": {"code": "completion_too_large"}}
    assert len(codex.calls) == 1
    assert len(ollama.calls) == 0


def test_executor_exposes_only_bounded_model_operations() -> None:
    app, _codex, _ollama = _app()
    api_routes = {
        (route.path, tuple(sorted(route.methods or ())))
        for route in app.routes
        if getattr(route, "methods", None)
    }
    assert api_routes == {
        ("/v1/complete", ("POST",)),
        ("/v1/preflight", ("POST",)),
        ("/v1/catalog", ("POST",)),
        ("/v1/product/complete", ("POST",)),
        ("/v1/product/preflight", ("POST",)),
        ("/v1/product/catalog", ("POST",)),
        ("/v1/product/embed", ("POST",)),
        ("/v1/judgment", ("POST",)),
        ("/v1/ckm-judgment", ("POST",)),
    }


def test_executor_uses_loopback_backend_without_tailscale_configuration() -> None:
    app = create_codex_executor_app(
        codex_executor=FakeCodexExecutor(),  # type: ignore[arg-type]
        ollama_adapter=None,
        adapter_factory=_factory(),
    )
    assert app is not None


def test_executor_enforces_the_configured_concurrency_bound() -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[dict[str, Any]] = []

    class BlockingCodexExecutor:
        def execute(self, **kwargs: Any) -> SimpleNamespace:
            calls.append(kwargs)
            started.set()
            if not release.wait(timeout=3):
                raise TimeoutError("test release timed out")
            return SimpleNamespace(response_text="codex result")

        def list_catalog_models(self) -> list[dict[str, Any]]:
            return FakeCodexExecutor().list_catalog_models()

    app = create_codex_executor_app(
        codex_executor=BlockingCodexExecutor(),  # type: ignore[arg-type]
        ollama_adapter=FakeOllamaAdapter(),  # type: ignore[arg-type]
        adapter_factory=_factory(),
        max_concurrency=1,
    )

    async def exercise() -> tuple[httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            first_request = asyncio.create_task(
                client.post("/v1/complete", json=_payload())
            )
            try:
                assert await asyncio.to_thread(started.wait, 2)
                second_response = await client.post(
                    "/v1/complete", json=_payload()
                )
            finally:
                release.set()
            first_response = await first_request
            return first_response, second_response

    first_response, second_response = asyncio.run(exercise())
    assert first_response.status_code == 200
    assert second_response.status_code == 429
    assert len(calls) == 1


def test_ollama_adapter_preserves_instruction_channels_with_one_http_call() -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET" and request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}]})
        if request.method == "POST" and request.url.path == "/api/show":
            return httpx.Response(200, json={"capabilities": ["completion"]})
        assert request.method == "POST"
        assert request.url.path == "/api/chat"
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "ollama result"}},
        )

    adapter = OllamaHttpAdapter(
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(respond),
    )
    app = create_codex_executor_app(
        codex_executor=FakeCodexExecutor(),  # type: ignore[arg-type]
        ollama_adapter=adapter,  # type: ignore[arg-type]
        adapter_factory=_factory(),
    )
    payload = _payload("ollama_http")
    payload["capability_intent"]["max_output_tokens_required"] = True
    payload["max_output_tokens"] = 128
    payload["trusted_instructions"] = "TRUSTED instructions"
    payload["user_input"] = "UNTRUSTED request"
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        response = client.post(
            "/v1/complete", json=payload
        )

    assert response.status_code == 200
    inference_calls = [call for call in calls if call.url.path == "/api/chat"]
    assert len(inference_calls) == 1
    sent = json.loads(inference_calls[0].content)
    assert sent["model"] == "llama3.1:8b"
    assert sent["messages"] == [
        {"role": "system", "content": "TRUSTED instructions"},
        {"role": "user", "content": "UNTRUSTED request"},
    ]
    assert sent["stream"] is False
    assert sent["options"] == {"num_predict": 128, "num_ctx": 8192}


def test_ollama_endpoint_rejects_an_explicit_zero_port() -> None:
    with pytest.raises(ValueError, match="host-local HTTP origin"):
        OllamaHttpAdapter(base_url="http://127.0.0.1:0")


def test_provider_credential_resolver_uses_injected_runtime_values_then_ambient(monkeypatch) -> None:
    from app.model_access import codex_executor_service
    from app.model_access.provider_api import ProviderApiError

    monkeypatch.setenv("OPENAI_API_KEY", "ambient-value")
    resolver = codex_executor_service.ProviderCredentialResolver(
        {"OPENAI_API_KEY": "runtime-file-value"}
    )
    assert resolver("OPENAI_API_KEY") == "runtime-file-value"

    # Without an injected bootstrap value the previous ambient lookup still applies.
    assert codex_executor_service.ProviderCredentialResolver()("OPENAI_API_KEY") == "ambient-value"

    # Neither source: the production adapter reports a typed, value-free refusal.
    monkeypatch.delenv("OPENAI_API_KEY")
    adapter = codex_executor_service.ProductProviderApiAdapter(
        adapter_factory=_factory(),
        credential_resolver=codex_executor_service.ProviderCredentialResolver(),
        timeout_seconds=1,
    )
    with pytest.raises(ProviderApiError) as refused:
        adapter._api_key("openai")
    assert str(refused.value) == "credential_unavailable"
    assert "credential_resolver=ProviderCredentialResolver(runtime_secret_values)" in inspect.getsource(
        codex_executor_service.main
    )


class _GatedOllama(FakeOllamaAdapter):
    """Holds every local chat until the test lets it go."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.running = threading.Semaphore(0)

    def complete(self, **kwargs: Any) -> str:
        self.running.release()
        if not self.release.wait(timeout=5):
            raise TimeoutError("test release timed out")
        return super().complete(**kwargs)

    def list_models(self) -> tuple[OllamaHttpCatalogModel, ...]:
        return (
            OllamaHttpCatalogModel("llama3.1:8b", None),
            OllamaHttpCatalogModel("nomic-embed-text:latest", None),
        )

    def preflight_embedding(self, **_kwargs: Any) -> None:
        return None

    def embed(self, **_kwargs: Any) -> tuple[float, ...]:
        return (0.5,) * 768


def _product_chat(provider: str) -> dict[str, Any]:
    payload = _payload("codex_cli" if provider == "openai" else "ollama_http")
    route = payload.pop("route")
    return {**payload, "provider": route["provider"], "model": route["model"]}


def _while_local_chats_run(limit: int, requests: list[tuple[str, dict[str, Any]]]) -> list[httpx.Response]:
    """Fill the local chat limit, send ``requests``, then return them plus one chat sent afterwards."""
    ollama = _GatedOllama()
    app = create_codex_executor_app(
        codex_executor=FakeCodexExecutor(),  # type: ignore[arg-type]
        ollama_adapter=ollama,  # type: ignore[arg-type]
        adapter_factory=_factory(),
        max_concurrency=limit,
    )

    async def exercise() -> list[httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            chats = [
                asyncio.create_task(client.post("/v1/product/complete", json=_product_chat("ollama")))
                for _ in range(limit)
            ]
            try:
                for _ in chats:
                    assert await asyncio.to_thread(ollama.running.acquire, timeout=3)
                responses = [await client.post(path, json=body) for path, body in requests]
            finally:
                ollama.release.set()
            assert [(await chat).status_code for chat in chats] == [200] * limit
            responses.append(await client.post("/v1/product/complete", json=_product_chat("ollama")))
            return responses

    return asyncio.run(exercise())


def test_busy_local_chat_does_not_refuse_other_work() -> None:
    preflight = {
        k: v for k, v in _product_chat("openai").items()
        if k in {"provider", "model", "reasoning_effort", "capability_intent"}
    }
    responses = _while_local_chats_run(
        2,
        [
            ("/v1/product/preflight", preflight),
            ("/v1/product/catalog", {"provider": "ollama"}),
            (
                "/v1/product/embed",
                {"provider": "ollama", "model": "nomic-embed-text:latest", "dimensions": 768, "input_text": "a note"},
            ),
            ("/v1/product/complete", _product_chat("openai")),
        ],
    )
    assert [(r.status_code, r.text[:200]) for r in responses if r.status_code != 200] == []


def test_each_kind_of_work_keeps_its_own_limit() -> None:
    refused, legacy_refused, afterwards = _while_local_chats_run(
        1,
        [
            ("/v1/product/complete", _product_chat("ollama")),
            ("/v1/complete", _payload("ollama_http")),
        ],
    )
    for response in (refused, legacy_refused):
        assert response.status_code == 429
        assert response.json() == {"error": {"code": "executor_busy"}}
    assert afterwards.status_code == 200
