"""One bounded, single-request Ollama chat adapter for the local executor host."""

from __future__ import annotations

import ipaddress
import json
import math
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.llm.ollama_window import candidate_windows, is_window_refusal
from app.model_access.remote_contract import inline_schema_validator


MAX_OLLAMA_METADATA_BYTES = 256_000
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class OllamaHttpError(RuntimeError):
    """Secret-free adapter failure code; it never includes request/response data."""

    def __init__(self, failure_code: str) -> None:
        self.failure_code = failure_code
        super().__init__(failure_code)


@dataclass(frozen=True)
class OllamaHttpPreflight:
    model: str
    model_capabilities: tuple[str, ...]
    structured_output_supported: bool
    native_tools_supported: bool


@dataclass(frozen=True)
class OllamaHttpCatalogModel:
    """Installed model identity and local pull/update time; not release chronology."""

    model: str
    local_modified_at: datetime | None


def _require_loopback_base_url(
    base_url: str, *, host_local_hosts: frozenset[str] = frozenset()
) -> str:
    """The chat URL for a loopback origin, or for a hostname the operator declared host-local."""
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        if host is None:
            raise ValueError("unsupported Ollama endpoint")
        loopback = host == "localhost" or host in host_local_hosts
        if not loopback:
            loopback = ipaddress.ip_address(host).is_loopback
        if (
            parsed.scheme != "http"
            or not loopback
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("unsupported Ollama endpoint")
        port = parsed.port if parsed.port is not None else 11434
        if not 1 <= port <= 65535:
            raise ValueError("unsupported Ollama port")
    except (TypeError, ValueError) as exc:
        raise ValueError("Ollama endpoint must be a host-local HTTP origin") from exc
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return f"http://{authority}/api/chat"


def _strict_json_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"unsupported JSON constant: {value}")


class OllamaHttpAdapter:
    """Send exactly one bounded request to the configured loopback Ollama endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 120.0,
        max_output_bytes: int = 512_000,
        transport: httpx.BaseTransport | None = None,
        host_local_hosts: frozenset[str] = frozenset(),
    ) -> None:
        if timeout_seconds <= 0 or max_output_bytes <= 0:
            raise ValueError("Ollama adapter bounds must be positive")
        self._url = _require_loopback_base_url(base_url, host_local_hosts=host_local_hosts)
        self._api_root = self._url.removesuffix("/api/chat")
        self._max_output_bytes = max_output_bytes
        # Cold inference may need a long window; metadata must not occupy the
        # shared executor slots for that duration. Preserve shorter caller bounds.
        self._metadata_timeout = httpx.Timeout(min(timeout_seconds, 120.0))
        client_transport = transport or httpx.HTTPTransport(retries=0)
        self._client = httpx.Client(
            transport=client_transport,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
        )

    def preflight(self, *, model: str) -> OllamaHttpPreflight:
        """Probe only local metadata; this method never calls the inference API."""
        if not isinstance(model, str) or not _MODEL_ID.fullmatch(model):
            raise OllamaHttpError("ollama_model_unavailable")

        tags = self._metadata_request(
            "GET", f"{self._api_root}/api/tags", failure_code="ollama_unavailable"
        )
        models = tags.get("models")
        if not isinstance(models, list) or len(models) > 4_096:
            raise OllamaHttpError("ollama_response_invalid")
        if not any(
            isinstance(item, dict)
            and (item.get("name") == model or item.get("model") == model)
            for item in models
        ):
            raise OllamaHttpError("ollama_model_unavailable")

        details = self._metadata_request(
            "POST",
            f"{self._api_root}/api/show",
            payload={"model": model},
            failure_code="ollama_model_unavailable",
        )
        raw_capabilities = details.get("capabilities")
        if (
            not isinstance(raw_capabilities, list)
            or any(not isinstance(value, str) or not value for value in raw_capabilities)
            or len(raw_capabilities) > 64
        ):
            raise OllamaHttpError("ollama_model_capabilities_unavailable")
        capabilities = tuple(sorted(set(raw_capabilities)))
        if "completion" not in capabilities:
            raise OllamaHttpError("ollama_completion_unavailable")

        # Ollama's chat API accepts JSON Schema through `format`; that is an
        # adapter-level capability. The current adapter does not execute tools,
        # so model metadata can never elevate native_tools.
        return OllamaHttpPreflight(
            model=model,
            model_capabilities=capabilities,
            structured_output_supported=True,
            native_tools_supported=False,
        )

    def preflight_embedding(self, *, model: str) -> None:
        """Verify a local model declares embedding capability without inference."""
        if not isinstance(model, str) or not _MODEL_ID.fullmatch(model):
            raise OllamaHttpError("ollama_model_unavailable")
        tags = self._metadata_request(
            "GET", f"{self._api_root}/api/tags", failure_code="ollama_unavailable"
        )
        models = tags.get("models")
        if not isinstance(models, list) or len(models) > 4_096:
            raise OllamaHttpError("ollama_response_invalid")
        if not any(
            isinstance(item, dict)
            and (item.get("name") == model or item.get("model") == model)
            for item in models
        ):
            raise OllamaHttpError("ollama_model_unavailable")
        details = self._metadata_request(
            "POST",
            f"{self._api_root}/api/show",
            payload={"model": model},
            failure_code="ollama_model_unavailable",
        )
        capabilities = details.get("capabilities")
        if (
            not isinstance(capabilities, list)
            or any(not isinstance(value, str) or not value for value in capabilities)
            or len(capabilities) > 64
        ):
            raise OllamaHttpError("ollama_model_capabilities_unavailable")
        if "embedding" not in capabilities:
            raise OllamaHttpError("ollama_embedding_unavailable")

    def embed(
        self,
        *,
        model: str,
        input_text: str,
        dimensions: int,
    ) -> tuple[float, ...]:
        """Dispatch exactly once to Ollama's current `/api/embed` endpoint."""
        if (
            not isinstance(model, str)
            or not _MODEL_ID.fullmatch(model)
            or not input_text
            or not 1 <= dimensions <= 4096
        ):
            raise OllamaHttpError("ollama_request_invalid")
        payload = {
            "model": model,
            "input": input_text,
            "dimensions": dimensions,
            "truncate": False,
        }
        try:
            with self._client.stream(
                "POST", f"{self._api_root}/api/embed", json=payload
            ) as response:
                if response.status_code != 200:
                    raise OllamaHttpError("ollama_embedding_request_failed")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > self._max_output_bytes:
                        raise OllamaHttpError("ollama_output_too_large")
                    body.extend(chunk)
        except OllamaHttpError:
            raise
        except httpx.TimeoutException as exc:
            raise OllamaHttpError("ollama_timeout") from exc
        except httpx.HTTPError as exc:
            raise OllamaHttpError("ollama_unavailable") from exc

        try:
            result = json.loads(
                bytes(body).decode("utf-8", errors="strict"),
                object_pairs_hook=_strict_json_object_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
            raise OllamaHttpError("ollama_response_invalid") from exc
        if not isinstance(result, dict) or result.get("model") != model:
            raise OllamaHttpError("ollama_response_invalid")
        embeddings = result.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != 1:
            raise OllamaHttpError("ollama_response_invalid")
        raw_vector = embeddings[0]
        if not isinstance(raw_vector, list) or not raw_vector or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in raw_vector
        ):
            raise OllamaHttpError("ollama_response_invalid")
        vector = tuple(float(value) for value in raw_vector)
        if len(vector) != dimensions:
            raise OllamaHttpError("ollama_embedding_dimension_mismatch")
        return vector

    def list_models(self) -> tuple[OllamaHttpCatalogModel, ...]:
        """List installed local model metadata without calling inference or `/api/show`."""
        tags = self._metadata_request(
            "GET", f"{self._api_root}/api/tags", failure_code="ollama_unavailable"
        )
        raw_models = tags.get("models")
        if not isinstance(raw_models, list) or not raw_models or len(raw_models) > 4_096:
            raise OllamaHttpError("ollama_response_invalid")
        models: list[OllamaHttpCatalogModel] = []
        seen: set[str] = set()
        for raw in raw_models:
            if not isinstance(raw, dict):
                raise OllamaHttpError("ollama_response_invalid")
            model = raw.get("name", raw.get("model"))
            if not isinstance(model, str) or not _MODEL_ID.fullmatch(model) or model in seen:
                raise OllamaHttpError("ollama_response_invalid")
            seen.add(model)
            modified = raw.get("modified_at")
            if modified is None:
                local_modified_at = None
            elif isinstance(modified, str):
                try:
                    local_modified_at = datetime.fromisoformat(modified.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise OllamaHttpError("ollama_response_invalid") from exc
                if local_modified_at.tzinfo is None or local_modified_at.utcoffset() is None:
                    raise OllamaHttpError("ollama_response_invalid")
            else:
                raise OllamaHttpError("ollama_response_invalid")
            models.append(OllamaHttpCatalogModel(model, local_modified_at))
        return tuple(sorted(models, key=lambda item: item.model))

    def _metadata_request(
        self,
        method: str,
        url: str,
        *,
        failure_code: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            with self._client.stream(
                method, url, json=payload, timeout=self._metadata_timeout
            ) as response:
                if response.status_code != 200:
                    raise OllamaHttpError(failure_code)
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > MAX_OLLAMA_METADATA_BYTES:
                        raise OllamaHttpError("ollama_response_too_large")
                    body.extend(chunk)
        except OllamaHttpError:
            raise
        except httpx.TimeoutException as exc:
            raise OllamaHttpError("ollama_timeout") from exc
        except httpx.HTTPError as exc:
            raise OllamaHttpError("ollama_unavailable") from exc

        try:
            value = json.loads(
                bytes(body).decode("utf-8", errors="strict"),
                object_pairs_hook=_strict_json_object_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
            raise OllamaHttpError("ollama_response_invalid") from exc
        if not isinstance(value, dict):
            raise OllamaHttpError("ollama_response_invalid")
        return value

    def complete(
        self,
        *,
        model: str,
        trusted_instructions: str,
        user_input: str,
        output_schema: dict[str, Any] | None,
        literal_system_role_required: bool,
        max_output_tokens: int | None = None,
    ) -> str:
        schema_validator = None
        if output_schema is not None:
            try:
                schema_validator = inline_schema_validator(output_schema)
            except ValueError as exc:
                raise OllamaHttpError("ollama_schema_violation") from exc
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": trusted_instructions},
                {"role": "user", "content": user_input},
            ],
            "stream": False,
            "truncate": False,
        }
        if output_schema is not None:
            payload["format"] = output_schema
        options: dict[str, Any] = {}
        if max_output_tokens is not None:
            if max_output_tokens < 1:
                raise OllamaHttpError("ollama_request_invalid")
            options["num_predict"] = max_output_tokens

        for window in candidate_windows(payload["messages"], max_output_tokens):
            payload["options"] = {**options, "num_ctx": window}
            status, body = self._chat(payload)
            if not is_window_refusal(status, body):
                break
        else:
            raise OllamaHttpError("ollama_prompt_too_long")
        if status != 200:
            raise OllamaHttpError("ollama_request_failed")

        try:
            result = json.loads(
                body.decode("utf-8", errors="strict"),
                object_pairs_hook=_strict_json_object_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
            raise OllamaHttpError("ollama_response_invalid") from exc
        if not isinstance(result, dict):
            raise OllamaHttpError("ollama_response_invalid")
        message = result.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise OllamaHttpError("ollama_response_invalid")
        if message.get("tool_calls"):
            raise OllamaHttpError("ollama_tools_unavailable")

        content = message["content"]
        if not content or len(content.encode("utf-8")) > self._max_output_bytes:
            raise OllamaHttpError("ollama_output_too_large")
        if output_schema is not None:
            try:
                value = json.loads(
                    content,
                    object_pairs_hook=_strict_json_object_pairs,
                    parse_constant=_reject_json_constant,
                )
                if schema_validator is None:
                    raise ValueError("structured-output validator is unavailable")
                schema_validator.validate(value)
            except Exception as exc:
                raise OllamaHttpError("ollama_schema_violation") from exc
        # Ollama's chat endpoint always maps trusted instructions to the explicit system role.
        return content

    def _chat(self, payload: dict[str, Any]) -> tuple[int, bytes]:
        try:
            with self._client.stream("POST", self._url, json=payload) as response:
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > self._max_output_bytes:
                        raise OllamaHttpError("ollama_output_too_large")
                    body.extend(chunk)
                return response.status_code, bytes(body)
        except OllamaHttpError:
            raise
        except httpx.TimeoutException as exc:
            raise OllamaHttpError("ollama_timeout") from exc
        except httpx.HTTPError as exc:
            raise OllamaHttpError("ollama_unavailable") from exc

    def close(self) -> None:
        self._client.close()


__all__ = ["OllamaHttpAdapter", "OllamaHttpError", "OllamaHttpPreflight"]
