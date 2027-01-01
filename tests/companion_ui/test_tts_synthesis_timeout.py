"""Local speech gets a time limit that fits its real duration (#7192).

Synthesis used the general limit of the UI server, 30 s on DEV and TEST, so the
Listen button failed while the API was still working.
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from companion_ui.workspace.serve_dev_page import make_handler

# Slowest measured run with the longest allowed text. See
# LOCAL_FIRST_TTS_CONTRACT.md :: Synthesis Time.
LONGEST_MEASURED_SECONDS = 356.0


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float | None]] = []

    def post(self, url: str, *, timeout: float | None = None, **_: Any) -> dict[str, Any]:
        self.calls.append((url, timeout))
        return {"ok": True}


def _post(path: str, *, production_profile: bool) -> float | None:
    client = _Client()
    handler_cls = make_handler(
        client=client,  # type: ignore[arg-type]
        api_base_url="http://127.0.0.1:18001",
        production_profile=production_profile,
    )
    raw = json.dumps({"text": "Hej.", "rate": 1.0}).encode("utf-8")
    handler = handler_cls.__new__(handler_cls)
    handler.path = path
    handler.rfile = io.BytesIO(raw)
    handler.headers = {"Content-Length": str(len(raw))}
    handler.client_address = ("127.0.0.1", 50000)
    replies: list[int] = []
    handler._send_json = lambda status, payload, **_: replies.append(status)
    handler.do_POST()
    assert replies == [200]
    assert [url for url, _ in client.calls] == [path]
    return client.calls[0][1]


@pytest.mark.parametrize("production_profile", [False, True])
def test_synthesis_gets_its_own_time_limit(production_profile: bool) -> None:
    limit = _post("/api/companion/tts/synthesize", production_profile=production_profile)

    assert limit is not None
    assert limit >= LONGEST_MEASURED_SECONDS


@pytest.mark.parametrize("path", ["/api/companion/tts/plan", "/api/panel/confirm"])
def test_other_routes_keep_their_time_limit(path: str) -> None:
    assert _post(path, production_profile=False) is None
