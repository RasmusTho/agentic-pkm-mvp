from __future__ import annotations

import http.client
import json

import pytest

from app.services.llm import LLMError, call_llm

_REFUSAL = b'{"error":"the input length exceeds the context length"}'
_ANSWER = b'{"message": {"role": "assistant", "content": "ok"}, "done": true}\n'


def _server(monkeypatch, refused: tuple[int, ...]) -> list[dict]:
    sent: list[dict] = []

    class Connection:
        def __init__(self, *_args, **_kwargs) -> None:
            self.chunks: list[bytes] = []
            self.status = 200

        def request(self, _method, _path, body, headers) -> None:
            sent.append(json.loads(body))
            if sent[-1]["options"]["num_ctx"] in refused:
                self.status, self.chunks = 400, [_REFUSAL]
            else:
                self.chunks = [_ANSWER]

        def getresponse(self) -> Connection:
            return self

        def read(self, _size: int) -> bytes:
            return self.chunks.pop() if self.chunks else b""

        def close(self) -> None:
            return None

    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr("app.services.llm._DEFAULT_MAX_RETRIES", 0)
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    return sent


def test_direct_chat_requests_a_window_that_holds_the_prompt(monkeypatch) -> None:
    sent = _server(monkeypatch, refused=(8192,))
    call_llm("qa", {"system": "", "user": "x" * 16000}, kind="qa.draft")
    assert [body["options"]["num_ctx"] for body in sent] == [8192, 16384]
    assert all(body["truncate"] is False for body in sent)


def test_direct_chat_fails_when_the_prompt_cannot_fit(monkeypatch) -> None:
    sent = _server(monkeypatch, refused=(8192, 16384))
    with pytest.raises(LLMError):
        call_llm("qa", {"system": "", "user": "x" * 90000}, kind="qa.draft")
    assert [body["options"]["num_ctx"] for body in sent] == [16384]
