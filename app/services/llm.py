from __future__ import annotations

import http.client
import json
import os
import socket
import time
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse

import requests

from app.llm.ollama_window import candidate_windows, is_window_refusal
from app.llm.trace import log_llm_call
from app.settings.env_defaults import env_float


_DISPATCH_PROVIDERS = frozenset({"mock", "ollama", "openai", "deepseek"})

_DEFAULT_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "3"))
_DEFAULT_BASE_DELAY = float(os.getenv("LLM_BASE_DELAY", "0.1"))


class LLMError(Exception):
    pass


class LLMBackendTimeout(LLMError):
    def __init__(self, *, provider: str, timeout_seconds: float) -> None:
        self.provider = provider
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"{provider} backend timed out after {timeout_seconds:g}s"
        )


def _minimal_validate(payload: dict, schema: dict) -> None:
    req = schema.get("required", [])
    for k in req:
        if k not in payload:
            raise ValueError(f"schema required key missing: {k}")
    if "decision" in payload and "properties" in schema:
        dec_enum = schema["properties"].get("decision", {}).get("enum")
        if dec_enum and payload["decision"] not in dec_enum:
            raise ValueError("schema enum violation: decision")


def validate_json(raw: str, schema_path: str) -> Dict[str, Any]:
    data = json.loads(raw)
    try:
        with open(schema_path, "r", encoding="utf-8") as f:
            schema = json.load(f)
        _minimal_validate(data, schema)
    except Exception:
        pass
    return data


def _ollama_base_url(override: str | None = None) -> str:
    if override is not None:
        base_url = override.strip().rstrip("/")
        if not base_url:
            raise RuntimeError("Ollama base URL override must not be empty")
        return base_url
    base_url = (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_HOST")
        or os.getenv("OLLAMA_URL")
        or os.getenv("OPENAI_BASE_URL")
        or ""
    ).rstrip("/")
    if not base_url:
        raise RuntimeError("OLLAMA_BASE_URL, OLLAMA_HOST, OLLAMA_URL, or OPENAI_BASE_URL is required for ollama provider")
    return base_url


def _normalize_ollama_path(path: str) -> str:
    clean = (path or "").rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def _ollama_chat(
    system: str,
    user: str,
    model: str,
    temperature: float = 0.0,
    timeout: float | None = None,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | str | None = None,
    base_url_override: str | None = None,
) -> str:
    if timeout is None:
        timeout = env_float("LLM_TIMEOUT")
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "options": {"temperature": temperature},
        "truncate": False,
    }
    if max_tokens is not None:
        body["options"]["num_predict"] = int(max_tokens)
    if response_format is not None:
        # Ollama structured outputs: "json" for JSON mode, or a JSON Schema
        # object for schema-constrained decoding (KERNEL-07).
        body["format"] = response_format

    base = _ollama_base_url(base_url_override)
    parsed = urlparse(base)
    host = parsed.hostname
    if not host:
        raise RuntimeError("OLLAMA_HOST or OLLAMA_URL must include a hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    prefix = _normalize_ollama_path(parsed.path)
    path = f"{prefix}/api/chat" if prefix else "/api/chat"

    for window in candidate_windows(body["messages"], max_tokens):
        body["options"]["num_ctx"] = window
        status, raw = _ollama_post(parsed.scheme, host, port, path, body, timeout)
        if not is_window_refusal(status, raw):
            break
    else:
        raise RuntimeError("ollama prompt does not fit the largest context window")
    if status != 200:
        raise RuntimeError(f"ollama http {status}")
    text = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if "message" in obj and "content" in obj["message"]:
                text += obj["message"]["content"]
        except Exception:
            text += line
    return text.strip()


def _ollama_post(
    scheme: str, host: str, port: int, path: str, body: dict[str, Any], timeout: float
) -> tuple[int, bytes]:
    conn_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_class(host, port, timeout=timeout)
    try:
        try:
            conn.request("POST", path, body=json.dumps(body), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            buf = []
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                buf.append(chunk)
            return resp.status, b"".join(buf)
        except (TimeoutError, socket.timeout) as exc:
            raise LLMBackendTimeout(provider="ollama", timeout_seconds=timeout) from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _deterministic_llm_response() -> str:
    return json.dumps(
        {
            "decision": "A",
            "similarity": 0.92,
            "confidence": 0.8,
            "scores": {"A": {"total": 8.0}, "B": {"total": 7.7}},
            "reason": "concise wins",
            "hybrid": {"take_from": "A", "carry_over_items": []},
            "ask_prompt": "",
            "policy_flags": ["provenance_preserved"],
        }
    )


def _deterministic_reasoning_response() -> str:
    return json.dumps(
        {
            "claims": [
                {
                    "id": "det-claim-1",
                    "object_uuid": "det-object",
                    "text": "Deterministic claim about the note.",
                    "modality": "assertion",
                    "confidence": 0.8,
                }
            ],
            "evidence": [
                {
                    "id": "det-evidence-1",
                    "object_uuid": "det-object",
                    "source_ref": "deterministic-source",
                    "kind": "document",
                    "strength": 0.7,
                }
            ],
            "inferences": [
                {
                    "id": "det-inf-1",
                    "premises": ["det-claim-1"],
                    "conclusion_id": "det-claim-1",
                    "type": "support",
                    "rationale": "Deterministic rationale.",
                }
            ],
        }
    )


def _deterministic_ranking_response(object_ids: list[str]) -> str:
    ranking = []
    for idx, oid in enumerate(object_ids):
        score = max(0.0, 1.0 - 0.05 * idx)
        ranking.append({"object_uuid": oid, "score": score, "reason": f"Deterministic ranking for {oid}"})
    if not ranking:
        ranking = [{"object_uuid": "det-object", "score": 0.9, "reason": "Deterministic ranking"}]
    return json.dumps({"ranking": ranking})


def with_llm_retries(
    fn: Callable[[], Any], *, max_retries: int | None = None, base_delay: float | None = None
) -> Any:
    mr = _DEFAULT_MAX_RETRIES if max_retries is None else max_retries
    bd = _DEFAULT_BASE_DELAY if base_delay is None else base_delay
    attempt = 0
    while True:
        try:
            return fn()
        except LLMBackendTimeout:
            raise
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            attempt += 1
            if attempt > mr:
                raise LLMError(f"LLM call failed after {mr} retries") from exc
            time.sleep(max(bd, 0.0) * attempt)


def _normalize_provider(value: str | None) -> str:
    if not value:
        return ""
    normalized = value.strip().lower()
    if normalized == "llm":
        return "ollama"
    if normalized in {"", "fake"}:
        return "mock"
    return normalized


def _normalize_model(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _default_model() -> str:
    return os.getenv("LLM_MODEL", os.getenv("MERGE_LLM_MODEL", "llama3.1:8b"))


def _extract_openai_content(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if isinstance(message, dict):
        return str(message.get("content") or "")
    return ""


def _http_chat(
    *,
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout: float,
    temperature: float = 0.0,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | str | None = None,
    evaluation_request: bool = False,
) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
    if evaluation_request:
        # Opt-in measured eval uses Standard text billing and GPT-5-compatible limits.
        payload.pop("temperature")
        payload["service_tier"] = "default"
        payload["reasoning_effort"] = "none"
    if max_tokens is not None:
        payload["max_completion_tokens" if evaluation_request else "max_tokens"] = int(max_tokens)
    if response_format is not None:
        # OpenAI-compatible JSON mode. NOTE: the caller's JSON Schema is NOT
        # transmitted on this path — a dict response_format degrades to generic
        # {"type": "json_object"}, so the model is only nudged toward JSON and
        # schema misses (wrong enum member, missing field) surface as UNKNOWN
        # re-asks instead of being prevented by constrained decoding. Safe
        # (caller-side validate_payload in app/components/llm/constrained.py is
        # the real gate) but classification availability is lower here than on
        # the Ollama path, which does receive the schema object via `format`.
        payload["response_format"] = {"type": "json_object"}
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        data=json.dumps(payload),
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    content = _extract_openai_content(data)
    # An HTTP 200 with no content is a silent provider failure: a truncated or
    # empty completion would otherwise propagate as an empty answer and
    # manufacture a false-green synthesis receipt (#2190). Fail loud instead.
    if not str(content or "").strip():
        raise LLMError(
            f"real provider returned an empty response on HTTP {resp.status_code} "
            f"(model={model}); refusing to treat a blank completion as success"
        )
    return content, data


def call_llm(
    name: str,
    pack: Dict[str, Any],
    *,
    agent: str | None = None,
    kind: str | None = None,
    trace_id: Optional[str] = None,
    provider_override: str | None = None,
    model_override: str | None = None,
    timeout_seconds: float | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | str | None = None,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
    usage_observer: Callable[[dict[str, Any]], None] | None = None,
    record_content: bool = True,
) -> str:
    def _deterministic_response_for_kind() -> str:
        if kind and "ranking" in str(kind):
            return _deterministic_ranking_response([str(p) for p in pack.values() if isinstance(p, str)])
        if kind and "reasoning" in str(kind):
            return _deterministic_reasoning_response()
        return _deterministic_llm_response()

    def _parsed(obj: str) -> dict[str, Any]:
        try:
            return json.loads(obj or "{}")
        except Exception:
            return {}

    provider = _normalize_provider(provider_override) or _normalize_provider(os.getenv("LLM_PROVIDER")) or "mock"
    model = _normalize_model(model_override) or _default_model()
    # Existing environment values are one-release bootstrap overrides.  The
    # compiled route supplies the normal value without introducing a second
    # provider/model selection path.
    if "LLM_TEMPERATURE" in os.environ:
        temperature = float(os.environ["LLM_TEMPERATURE"])
    elif temperature is None:
        temperature = 0.0
    if "LLM_TIMEOUT" in os.environ:
        timeout = env_float("LLM_TIMEOUT")
    elif timeout_seconds is not None:
        timeout = timeout_seconds
    else:
        timeout = env_float("LLM_TIMEOUT")
    system = pack.get("system", "")
    user = pack.get("user", "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    response_text: str
    response_payload: dict[str, Any] = {}
    kind_lower = (kind or "").lower()

    if provider not in _DISPATCH_PROVIDERS:
        raise LLMError(
            f"unsupported LLM provider {provider!r}; deterministic stub responses are "
            "confined to provider == 'mock'"
        )
    if provider == "mock":
        mock_override = os.getenv("LLM_MOCK_RESPONSE")
        use_override = False
        if mock_override and "reasoning" not in kind_lower and "ranking" not in kind_lower:
            stripped = mock_override.strip()
            if any(token in kind_lower for token in ("qa", "ask")):
                use_override = True
            elif stripped.startswith("{") or stripped.startswith("["):
                use_override = True
            elif not kind_lower:
                use_override = True
        if use_override:
            response_text = mock_override
        else:
            response_text = _deterministic_response_for_kind()
        response_payload = {"content": response_text}

        # Deterministic stub backfill is confined to provider == "mock" (#2108).
        # Only the deterministic provider may substitute a canned response when
        # the (mock) content is empty or the reasoning/ranking shape is missing.
        # Real providers must never be silently replaced by a stub — a swallowed
        # provider error that returns canned text manufactures a false-green
        # synthesis receipt and defeats the fail-loud promotion caution
        # (#1997/#1999, ASK synthesis gate #2026).
        if str(response_text or "").strip() in {"", "{}"}:
            response_text = _deterministic_response_for_kind()
            response_payload = {"content": response_text}
        parsed = _parsed(response_text)
        if kind and "reasoning" in str(kind):
            if not parsed or not parsed.get("claims") and not parsed.get("evidence"):
                response_text = _deterministic_reasoning_response()
                response_payload = {"content": response_text}
        if kind and "ranking" in str(kind):
            parsed = _parsed(response_text)
            if not parsed or not parsed.get("ranking"):
                response_text = _deterministic_ranking_response(
                    [str(p) for p in pack.values() if isinstance(p, str)]
                )
                response_payload = {"content": response_text}
    elif provider == "ollama":
        try:
            response_text = with_llm_retries(
                lambda: _ollama_chat(
                    system,
                    user,
                    str(model),
                    temperature,
                    timeout=timeout,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    base_url_override=base_url_override,
                )
            )
        except LLMBackendTimeout:
            raise
        except (LLMError, socket.timeout, ConnectionRefusedError, RuntimeError, OSError) as exc:
            raise LLMError(
                f"ollama provider call failed (model={model}); refusing to substitute a "
                f"deterministic response: {exc}"
            ) from exc
        # An HTTP 200 with no message content yields an empty string here. Treating
        # a blank completion as a successful answer manufactures a false-green
        # synthesis receipt (#2190); fail loud so the empty real-provider response
        # surfaces instead of propagating downstream.
        if not str(response_text or "").strip():
            raise LLMError(
                f"ollama provider returned an empty response (model={model}); "
                "refusing to treat a blank completion as success"
            )
        response_payload = {"content": response_text}
    elif provider == "openai":
        try:
            if api_key_override is not None:
                if not api_key_override.strip():
                    raise RuntimeError("OpenAI adapter API key override is empty")
                api_key = api_key_override
            else:
                api_key = os.environ["OPENAI_API_KEY"]
            url = ""
            if base_url_override is not None:
                url = base_url_override.strip().rstrip("/")
                if not url:
                    raise RuntimeError("OpenAI adapter base URL override is empty")
                if not url.endswith("/chat/completions"):
                    url += "/chat/completions"
            else:
                url = (os.getenv("OPENAI_BASE") or "").strip()
                if not url:
                    _base_url = (os.getenv("OPENAI_BASE_URL") or "").strip().rstrip("/")
                    if _base_url:
                        url = _base_url + "/chat/completions"
            if not url:
                raise RuntimeError("OPENAI_BASE_URL or OPENAI_BASE is required for openai provider")
            response_text, response_payload = _http_chat(
                url=url,
                api_key=api_key,
                model=str(model),
                messages=messages,
                timeout=timeout,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                **({"evaluation_request": True} if usage_observer is not None else {}),
            )
        except Exception as exc:
            raise LLMError(
                f"openai provider call failed (model={model}); refusing to substitute a "
                f"deterministic response: {exc}"
            ) from exc
    elif provider == "deepseek":
        try:
            api_key = os.environ["DEEPSEEK_API_KEY"]
            url = os.getenv("DEEPSEEK_BASE", "").strip()
            if not url:
                raise RuntimeError("DEEPSEEK_BASE is required for deepseek provider")
            response_text, response_payload = _http_chat(
                url=url,
                api_key=api_key,
                model=str(model),
                messages=messages,
                timeout=timeout,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
            )
        except Exception as exc:
            raise LLMError(
                f"deepseek provider call failed (model={model}); refusing to substitute a "
                f"deterministic response: {exc}"
            ) from exc
    if usage_observer is not None:
        # Evidence consumers receive only billing metadata, never message content.
        usage_observer({
            "model": response_payload.get("model"),
            "usage": response_payload.get("usage"),
            "service_tier": response_payload.get("service_tier"),
        })
    if record_content:
        log_llm_call(
            provider=provider or "unknown",
            model=str(model),
            agent=agent or name or "unknown",
            kind=kind or name or "unknown",
            messages=messages,
            response=response_payload,
            response_text=response_text,
            trace_id=trace_id,
        )

    return response_text


__all__ = ["call_llm", "LLMError", "validate_json", "with_llm_retries"]
