"""Tests for the real-note workspace browser dev server (#1103).

Verifies:
- Module exists and can be imported.
- Default config uses HOST=0.0.0.0, PORT=8111, COMPANION_API_BASE_URL=http://127.0.0.1:18001.
- Env overrides for host/port/API base URL are respected.
- render_index_html produces dev/staging marker.
- render_index_html includes configured API base URL.
- render_index_html includes note_path input.
- render_index_html renders note fields (title/path/artifact/body/hash) from render_fields() dict.
- render_index_html renders visible error state.
- render_index_html includes Panel/agent rail placeholder when note is present.
- handle_get calls the page/client path and renders title/path/artifact/body/hash on success.
- handle_get renders error state on WorkspaceClientError.
- Full HTTP round-trip: GET / returns HTML with dev marker.
- Full HTTP round-trip: GET /?note_path=... renders note fields.
- Full HTTP round-trip: error state is visible.
- No direct vault file access in serve_dev_page module.
- No named vaults are used as code configuration values.
"""

from __future__ import annotations

import ast
import json
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any, Optional

import httpx
import pytest

from companion_ui.workspace.workspace_http_client import (
    WorkspaceClientHTTPError,
    WorkspaceClientNetworkError,
)


# ---------------------------------------------------------------------------
# Fake HTTP client that matches the WorkspaceHttpClient.get / .post protocol
# ---------------------------------------------------------------------------


class _FakeClient:
    """Fake HTTP client — no network calls. Implements get/post protocol."""

    def __init__(
        self,
        *,
        get_result: Optional[dict] = None,
        get_error: Optional[Exception] = None,
    ) -> None:
        self._get_result = get_result
        self._get_error = get_error
        self.get_calls: list[tuple[str, dict]] = []
        self.get_headers: list[dict[str, str]] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []

    def get(
        self, url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        self.get_calls.append((url, params))
        self.get_headers.append(dict(headers or {}))
        if self._get_error is not None:
            raise self._get_error
        return self._get_result or {}

    def post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        self.post_calls.append((url, json))
        if url == "/api/companion/journaling/reflection/start":
            return {
                "state": "started",
                "note_path": str(json.get("note_path") or ""),
                "session_id": "reflection-session-1",
                "opening_turn": "What stood out today?",
            }
        return {}


class _WorkspaceWithOrientationClient:
    def __init__(self, *, workspace_payload: dict[str, Any], orientation_payload: dict[str, Any]) -> None:
        self._workspace_payload = workspace_payload
        self._orientation_payload = orientation_payload
        self.get_calls: list[tuple[str, dict[str, Any]]] = []

    def get(
        self, url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        self.get_calls.append((url, params))
        if url == "/api/companion/workspace":
            return self._workspace_payload
        if url == "/api/companion/orientation":
            return self._orientation_payload
        return {}

    def post(self, url: str, *, json: dict[str, Any]) -> dict[str, Any]:
        return {}


def _note_payload(
    note_path: str = "Some/Note.md",
    title: str = "Some Note",
    artifact_id: str = "art-123",
    content_hash: str = "sha256-deadbeef",
    body: str = "This is the note body.",
) -> dict:
    return {
        "artifact": {
            "note_path": note_path,
            "title": title,
            "artifact_id": artifact_id,
            "artifact_kind": "human_note",
            "content_hash": content_hash,
            "body": body,
            "identity_source": "frontmatter.uuid",
            "identity_state": "resolved",
            "companion_of": None,
            "owns_identity": True,
        },
        "canvas": {"session_state": "idle", "session_persistence": "in_memory"},
        "panel": {"state": "idle", "proposal_count": 0},
        "guards": {"canvas_enabled": True, "writeguard_status": "ok"},
        "runtime": {
            "environment_label": "dev",
            "api_base_url_label": "local-dev",
            "trace_id": "trace-server-1",
        },
        "suggestions": {},
    }


# ---------------------------------------------------------------------------
# Live HTTP server fixtures
# ---------------------------------------------------------------------------


def _start_server(
    client: _FakeClient,
    api_base_url: str,
    *,
    runtime_channel: str = "",
    runtime_git_sha: str = "",
) -> tuple[HTTPServer, int]:
    from companion_ui.workspace.serve_dev_page import make_handler

    handler_kwargs: dict[str, Any] = {
        "client": client,
        "api_base_url": api_base_url,
    }
    if runtime_channel:
        handler_kwargs["runtime_channel"] = runtime_channel
    if runtime_git_sha:
        handler_kwargs["runtime_git_sha"] = runtime_git_sha
    handler = make_handler(**handler_kwargs)
    server = HTTPServer(("127.0.0.1", 0), handler)  # port 0 = OS-assigned
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


@pytest.fixture
def live_server_ok():
    """Live server with a fake client that returns a note successfully."""
    payload = _note_payload()
    client = _FakeClient(get_result=payload)
    server, port = _start_server(client, "http://127.0.0.1:18001")
    yield {
        "port": port,
        "client": client,
        "payload": payload,
        "api_base_url": "http://127.0.0.1:18001",
    }
    server.shutdown()


@pytest.fixture
def live_server_error():
    """Live server with a fake client that always raises a network error."""
    client = _FakeClient(
        get_error=WorkspaceClientNetworkError("Connection refused"),
    )
    server, port = _start_server(client, "http://127.0.0.1:19999")
    yield {"port": port, "client": client, "api_base_url": "http://127.0.0.1:19999"}
    server.shutdown()


# ---------------------------------------------------------------------------
# Import / module-level tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "timeout_seconds,delay_seconds,capture_status",
    [("30.0", 2.2, 200), ("0.25", 0.5, 200), ("30.0", 0.0, 500)],
)
def test_managed_timeout_admits_bounded_slow_runtime(
    monkeypatch,
    timeout_seconds: str,
    delay_seconds: float,
    capture_status: int,
    capture_timeout_seconds: str | None = None,
    capture_path: str = "/api/companion/capture",
) -> None:
    """Real sockets admit slow reads/intake, retain finite deadlines and receipts."""
    from companion_ui.workspace.capture_modal import (
        CaptureAck,
        CaptureSessionState,
        SessionCapture,
        WRITTEN_UNACKNOWLEDGED,
        edit_draft,
        submit_draft,
    )
    from companion_ui.workspace.serve_dev_page import (
        CompanionThreadingHTTPServer,
        load_config,
        make_handler,
    )
    from companion_ui.workspace.workspace_http_client import WorkspaceHttpClient

    receipt = {
        "note_path": "Inbox/capture.md",
        "operation": "append",
        "adapter": "filesystem",
        "captured_at": "2026-10-10T00:00:00Z",
        "trace_id": "trace-slow-capture",
    }
    unacknowledged = {
        "detail": {
            "state": "not_acknowledged",
            "error": "authority_receipt_persistence_failed",
        },
    }
    capture_calls = []
    workspace_calls = []

    class DelayedRuntime(BaseHTTPRequestHandler):
        def respond(self, status: int, payload: dict, delay: float = 0.0) -> None:
            time.sleep(delay)
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The configured deadline has already closed this socket.

        def do_GET(self) -> None:
            if self.path.startswith("/api/companion/workspace?"):
                workspace_calls.append(self.path)
                self.respond(200, _note_payload(), delay_seconds)
            else:
                self.respond(200, {})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == capture_path:
                capture_calls.append(payload)
                self.respond(
                    capture_status,
                    receipt if capture_status == 200 else unacknowledged,
                    delay_seconds,
                )
            else:
                self.respond(200, {})

        def log_message(self, *args) -> None:
            pass

    runtime = ThreadingHTTPServer(("127.0.0.1", 0), DelayedRuntime)
    threading.Thread(target=runtime.serve_forever, daemon=True).start()
    monkeypatch.setenv("COMPANION_API_BASE_URL", f"http://127.0.0.1:{runtime.server_port}")
    monkeypatch.setenv("COMPANION_API_TIMEOUT_SECONDS", timeout_seconds)
    if capture_timeout_seconds is None:
        monkeypatch.delenv("COMPANION_CAPTURE_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("COMPANION_CAPTURE_TIMEOUT_SECONDS", capture_timeout_seconds)
    monkeypatch.delenv("COMPANION_ASK_TIMEOUT_SECONDS", raising=False)
    config = load_config()
    client = WorkspaceHttpClient(config["api_base_url"], timeout=config["api_timeout_seconds"])
    handler = make_handler(
        client=client,
        api_base_url=config["api_base_url"],
        ask_timeout_seconds=config["ask_timeout_seconds"],
        capture_timeout_seconds=config["capture_timeout_seconds"],
        production_profile=True,
    )
    gateway = CompanionThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{gateway.server_port}"
        workspace = httpx.get(origin, params={"note_path": "Some/Note.md"}, timeout=10.0)
        capture = httpx.post(
            origin + capture_path,
            json={"text": "one slow capture"},
            timeout=10.0,
        )
        assert len(workspace_calls) == 1
        assert capture_calls == [{"text": "one slow capture"}]
        if float(timeout_seconds) < delay_seconds:
            assert "Can't reach the vault right now" in workspace.text
        else:
            assert "This is the note body." in workspace.text
        if float(capture_timeout_seconds or timeout_seconds) < delay_seconds:
            assert capture.status_code == 502
            assert capture.json()["error"] == "runtime_unavailable"
            assert "timed out" in capture.json()["message"]
            pending = submit_draft(edit_draft(CaptureSessionState(), "one slow capture"), ack=None)
            assert pending.captures[0].ack is None
            assert pending.captures[0].state == "not_yet_written"
        else:
            assert capture.status_code == capture_status
            if capture_status == 200:
                assert capture.json() == receipt
                written = submit_draft(
                    edit_draft(CaptureSessionState(), "one slow capture"),
                    ack=CaptureAck(**capture.json()),
                )
                assert written.captures[0].state == "written"
                assert written.captures[0].ack.trace_id == receipt["trace_id"]
            else:
                assert capture.json() == unacknowledged
                pending = SessionCapture("one slow capture", WRITTEN_UNACKNOWLEDGED, ack=None)
                assert pending.ack is None
    finally:
        gateway.shutdown()
        gateway.server_close()
        runtime.shutdown()
        runtime.server_close()


class TestModuleImport:
    def test_module_importable(self) -> None:
        import companion_ui.workspace.serve_dev_page  # noqa: F401

    def test_load_config_importable(self) -> None:
        from companion_ui.workspace.serve_dev_page import load_config

        assert callable(load_config)

    def test_render_index_html_importable(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        assert callable(render_index_html)

    def test_handle_get_importable(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        assert callable(handle_get)

    def test_make_handler_importable(self) -> None:
        from companion_ui.workspace.serve_dev_page import make_handler

        assert callable(make_handler)

    def test_panel_confirm_is_same_origin_post_proxy_path(self) -> None:
        from companion_ui.workspace.serve_dev_page import make_handler

        handler = make_handler(
            client=_FakeClient(),
            api_base_url="http://127.0.0.1:18001",
        )

        assert "/api/panel/confirm" in handler._POST_PROXY_PATHS
        assert handler._post_path_allowed(handler, "/api/panel/confirm") is True

    def test_main_importable(self) -> None:
        from companion_ui.workspace.serve_dev_page import main

        assert callable(main)


# ---------------------------------------------------------------------------
# Default config and env override tests
# ---------------------------------------------------------------------------


class TestLoadConfig:
    def test_default_host(self, monkeypatch) -> None:
        monkeypatch.delenv("HOST", raising=False)
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["host"] == "0.0.0.0"

    def test_default_port(self, monkeypatch) -> None:
        monkeypatch.delenv("PORT", raising=False)
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["port"] == 8111

    def test_default_api_base_url(self, monkeypatch) -> None:
        monkeypatch.delenv("COMPANION_API_BASE_URL", raising=False)
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_base_url"] == "http://127.0.0.1:18001"

    def test_default_api_timeout(self, monkeypatch) -> None:
        monkeypatch.delenv("COMPANION_API_TIMEOUT_SECONDS", raising=False)
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_timeout_seconds"] == 2.0

    def test_api_timeout_override(self, monkeypatch) -> None:
        monkeypatch.setenv("COMPANION_API_TIMEOUT_SECONDS", "0.5")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_timeout_seconds"] == 0.5

    def test_api_timeout_invalid_value_uses_default(self, monkeypatch) -> None:
        monkeypatch.setenv("COMPANION_API_TIMEOUT_SECONDS", "not-a-number")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_timeout_seconds"] == 2.0

    def test_api_timeout_has_minimum_floor(self, monkeypatch) -> None:
        monkeypatch.setenv("COMPANION_API_TIMEOUT_SECONDS", "0.01")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_timeout_seconds"] == 0.25

    def test_host_override(self, monkeypatch) -> None:
        monkeypatch.setenv("HOST", "0.0.0.0")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["host"] == "0.0.0.0"

    def test_port_override(self, monkeypatch) -> None:
        monkeypatch.setenv("PORT", "8112")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["port"] == 8112

    def test_api_base_url_override(self, monkeypatch) -> None:
        monkeypatch.setenv("COMPANION_API_BASE_URL", "http://192.168.1.10:18001")
        from companion_ui.workspace.serve_dev_page import load_config

        assert load_config()["api_base_url"] == "http://192.168.1.10:18001"

    def test_all_overrides_together(self, monkeypatch) -> None:
        monkeypatch.setenv("HOST", "0.0.0.0")
        monkeypatch.setenv("PORT", "8113")
        monkeypatch.setenv("COMPANION_API_BASE_URL", "http://127.0.0.1:18000")
        from companion_ui.workspace.serve_dev_page import load_config

        cfg = load_config()
        assert cfg == {
            "host": "0.0.0.0",
            "port": 8113,
            "api_base_url": "http://127.0.0.1:18000",
            "api_timeout_seconds": 2.0,
            "ask_timeout_seconds": 120.0,
            "capture_timeout_seconds": None,
        }


# ---------------------------------------------------------------------------
# render_index_html — pure function tests
# ---------------------------------------------------------------------------


class TestRenderIndexHtml:
    def test_contains_dev_staging_marker(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(api_base_url="http://127.0.0.1:18001")
        assert "DEV" in html or "STAGING" in html

    def test_contains_api_base_url(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(api_base_url="http://127.0.0.1:18001")
        assert "Server-side runtime" in html
        assert "http://127.0.0.1:18001" not in html

    def test_contains_note_path_input(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(api_base_url="http://127.0.0.1:18001")
        assert 'name="note_path"' in html

    def test_contains_load_button(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(api_base_url="http://127.0.0.1:18001")
        assert "<button" in html

    def test_note_path_value_populated_in_input(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            note_path="Inbox/Todo.md",
        )
        assert "Inbox/Todo.md" in html

    def test_renders_fields_from_dict(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        fields = {
            "title": "Some Note",
            "note_path": "Some/Note.md",
            "artifact_id": "art-123",
            "content_hash": "sha256-deadbeef",
            "body": "This is the note body.",
            "panel_rail": "Panel / agent rail placeholder",
            "is_production_ui": False,
            "dev_page_label": "dev/staging",
        }
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            note_path="Some/Note.md",
            fields=fields,
        )
        assert "Some Note" in html
        assert "Some/Note.md" in html
        assert "art-123" in html
        assert "sha256-deadbeef" in html
        assert "This is the note body." in html

    def test_renders_rail_placeholder_when_fields_present(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        fields = {
            "title": "T",
            "note_path": "N.md",
            "artifact_id": "a",
            "content_hash": "h",
            "body": "b",
            "panel_rail": "Panel / agent rail placeholder",
            "is_production_ui": False,
            "dev_page_label": "dev/staging",
        }
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=fields,
        )
        assert "rail" in html.lower() or "panel" in html.lower()

    def test_workspace_renders_affordance_status_markers(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        fields = {
            "title": "T",
            "note_path": "N.md",
            "artifact_id": "a",
            "content_hash": "h",
            "body": "b",
            "panel_rail": "Panel / agent rail placeholder",
            "canvas_session_id": "session-1",
            "canvas_session_state": "active",
            "canvas_can_edit_body": True,
            "canvas_user_present": True,
            "canvas_session_persistence": "in_memory",
            "panel_state": "proposals-staged",
            "panel_proposal_count": 1,
            "panel_render": {"state": "proposals-staged", "label": "Proposal staged"},
            "panel_proposals": [
                {
                    "proposal_id": "proposal-1",
                    "artifact_id": "a",
                    "description": "Do thing",
                    "status": "staged",
                    "affordances": {"confirm": True, "correct": True, "reject": True},
                }
            ],
            "guard_canvas_enabled": True,
            "guard_writeguard_status": "ok",
            "is_production_ui": False,
            "dev_page_label": "dev/staging",
        }
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=fields,
        )

        assert 'data-affordance-status="active"' in html
        assert 'data-affordance-status="unavailable"' in html
        assert 'data-capability="canvas.applyBodyEdit"' in html
        assert 'data-runtime-backed="true"' in html

    def test_renders_runtime_safety_strip_and_identity_pills(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        fields = {
            "title": "Some Note",
            "note_path": "Some/Note.md",
            "artifact_id": "art-123",
            "artifact_kind": "human_note",
            "artifact_identity_source": "frontmatter.uuid",
            "artifact_identity_state": "resolved",
            "content_hash": "sha256-deadbeef",
            "body": "This is the note body.",
            "panel_rail": "Panel / agent rail placeholder",
            "runtime_environment_label": "dev",
            "runtime_api_base_url_label": "local-dev",
            "runtime_trace_id": "trace-123",
            "guard_canvas_enabled": False,
            "guard_writeguard_status": "blocked",
            "guard_degraded": True,
            "is_production_ui": False,
            "dev_page_label": "dev/staging",
        }
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=fields,
        )

        assert 'data-testid="workspace-primary-posture"' in html
        assert 'data-testid="workspace-runtime-channel"' in html
        assert "dev" in html
        assert "local-dev" in html
        assert 'data-testid="workspace-vault-identity"' in html
        assert "unresolved" in html
        assert 'data-testid="workspace-writeguard-state"' in html
        assert "blocked" in html
        assert 'data-testid="workspace-canvas-enabled-state"' in html
        assert "disabled" in html
        assert 'data-testid="workspace-artifact-identity-pill"' in html
        assert 'data-identity-state="resolved"' in html
        assert 'data-testid="workspace-content-hash-pill"' in html

    def test_error_state_is_visible(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:19999",
            note_path="Some/Note.md",
            error="Connection refused",
        )
        assert "error" in html.lower() or "Error" in html
        # #3361 (DESIGN_AUDIT.md §3.1 bug B2) — an unstructured transport
        # error never echoes its raw text; the calm posture copy replaces it.
        assert "Connection refused" not in html
        assert "Can't reach the vault right now" in html

    def test_note_not_found_renders_distinct_state(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        client = _FakeClient(
            get_error=WorkspaceClientHTTPError(
                404,
                '{"detail":{"error":"note_not_found","message":"No note exists for the requested note_path","note_path":"Missing/Note.md","trace_id":"trace-missing"}}',
            ),
        )
        html = handle_get(
            query_string="note_path=Missing%2FNote.md",
            client=client,
            api_base_url="http://127.0.0.1:18001",
        )

        assert 'data-testid="workspace-note-not-found-state"' in html
        assert "Note not found" in html
        assert "Missing/Note.md" in html

    def test_note_content_not_shown_when_only_error(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:19999",
            error="Connection refused",
        )
        assert "Artifact ID" not in html

    def test_html_escaping_in_note_path(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            note_path='<script>alert("xss")</script>',
        )
        # User-supplied XSS payload must be escaped; page has a legitimate <script> block
        assert 'value="&lt;script&gt;' in html or "&lt;script&gt;" in html
        # The raw un-escaped XSS payload must not appear as an attribute value
        assert 'value="<script>' not in html

    def test_html_escaping_in_error(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            error="<b>bad</b>",
        )
        # #3361 (DESIGN_AUDIT.md §3.1 bug B2) — an unstructured error string
        # never reaches user-facing copy at all (not even escaped): the calm
        # posture copy replaces it, so there is nothing to inject.
        assert "<b>bad</b>" not in html
        assert "&lt;b&gt;" not in html
        assert "Can't reach the vault right now" in html

    def test_valid_html_doctype(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(api_base_url="http://127.0.0.1:18001")
        assert html.strip().startswith("<!DOCTYPE html>")


# ---------------------------------------------------------------------------
# handle_get — unit tests with fake client
# ---------------------------------------------------------------------------


class TestHandleGet:
    def test_empty_query_renders_index_no_note(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        class _RootClient(_FakeClient):
            def get(
                self, url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None
            ) -> dict[str, Any]:
                self.get_calls.append((url, params))
                if url == "/api/companion/orientation":
                    return {}
                if url == "/api/companion/vault-browser":
                    return {
                        "notes": [
                            {
                                "note_path": "Notes/resume.md",
                                "title": "Resume plan",
                                "zone": "Notes",
                                "kind": "human_note",
                                "frontmatter_valid": True,
                                "missing_required_fields": [],
                            }
                        ],
                        "query": "",
                        "total_notes": 1,
                        "filtered_notes": 1,
                        "read_only": True,
                        "identity_available": True,
                        "vault_identity": {
                            "vault_name": "dev-vault",
                            "channel": "dev",
                            "provenance": "env",
                        },
                    }
                raise AssertionError(f"unexpected GET from empty-root surface: {url}")

        client = _RootClient()
        html = handle_get(
            query_string="",
            client=client,
            api_base_url="http://127.0.0.1:18001",
        )
        assert "DEV" in html or "STAGING" in html
        assert 'data-testid="workspace-reentry-orientation"' in html
        assert client.get_calls == [
            ("/api/companion/orientation", {}),
            # OBSSTAB-08 (#2615): entry-state path also fetches live health for
            # the ambient operator-health glyph.
            ("/api/health", {"model_access_sampling": "cache"}),
            ("/api/companion/vault-browser", {"q": "", "limit": 250}),
        ]
        assert 'data-testid="workspace-orientation-vault-entry"' in html
        assert 'data-read-only="true"' in html
        assert 'data-testid="workspace-vault-browser-note-link"' in html
        assert 'href="/?note_path=Notes/resume.md"' in html

    def test_note_path_param_triggers_api_call(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        client = _FakeClient(get_result=_note_payload())
        handle_get(
            query_string="note_path=Some%2FNote.md",
            client=client,
            api_base_url="http://127.0.0.1:18001",
        )
        assert len(client.get_calls) == 2
        workspace_url, workspace_params = client.get_calls[0]
        assert workspace_url == "/api/companion/workspace"
        assert workspace_params.get("note_path") == "Some/Note.md"
        assert client.get_calls[1] == ("/api/companion/orientation", {})

    def test_note_workspace_populates_relocated_orientation_telemetry(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        client = _WorkspaceWithOrientationClient(
            workspace_payload=_note_payload(),
            orientation_payload={
                "meta": {
                    "freshness": "fresh",
                    "as_of": "2026-06-10T12:00:00Z",
                    "trace_id": "trace-orientation-1",
                },
            },
        )

        html = handle_get(
            query_string="note_path=Some%2FNote.md",
            client=client,  # type: ignore[arg-type]
            api_base_url="http://127.0.0.1:18001",
        )

        assert client.get_calls == [
            ("/api/companion/workspace", {"note_path": "Some/Note.md"}),
            ("/api/companion/orientation", {}),
        ]
        pop_start = html.find('data-testid="workspace-runtime-status-popover"')
        pop_end = html.find("</details>", pop_start)
        assert pop_start >= 0
        popover_html = html[pop_start:pop_end]
        assert 'data-testid="workspace-freshness-as-of"' in popover_html
        assert 'data-testid="workspace-orientation-as-of"' in popover_html
        assert 'data-testid="workspace-orientation-trace-id"' in popover_html
        assert 'data-authority="read-only-projection"' in popover_html
        assert "fresh" in popover_html
        assert "2026-06-10T12:00:00Z" in popover_html
        assert "trace-orientation-1" in popover_html

    def test_successful_load_renders_note_fields(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        payload = _note_payload()
        client = _FakeClient(get_result=payload)
        html = handle_get(
            query_string="note_path=Some%2FNote.md",
            client=client,
            api_base_url="http://127.0.0.1:18001",
        )
        assert "Some Note" in html
        assert "art-123" in html
        assert "sha256-deadbeef" in html
        assert "This is the note body." in html

    def test_reflection_offer_reaches_explicit_same_origin_action(self) -> None:
        payload = _note_payload()
        payload["reflection_offer"] = {
            "label": "Reflect on today?",
            "action": "journaling.reflection.begin",
            "tap_required": True,
        }
        client = _FakeClient(get_result=payload)
        server, port = _start_server(client, "http://127.0.0.1:18001")
        try:
            page = httpx.get(
                f"http://127.0.0.1:{port}/?note_path=Some%2FNote.md",
                timeout=5.0,
            )
            assert page.status_code == 200
            assert 'data-testid="evening-reflection-offer"' in page.text
            assert 'data-action="journaling.reflection.begin"' in page.text
            assert "/api/companion/journaling/reflection/start" in page.text

            started = httpx.post(
                f"http://127.0.0.1:{port}/api/companion/journaling/reflection/start",
                json={"note_path": "Some/Note.md", "for_date": "2026-07-15"},
                timeout=5.0,
            )
        finally:
            server.shutdown()
            server.server_close()

        assert started.status_code == 200
        assert started.json()["state"] == "started"
        assert client.post_calls[-1] == (
            "/api/companion/journaling/reflection/start",
            {"note_path": "Some/Note.md", "for_date": "2026-07-15"},
        )

    def test_client_error_renders_error_state(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        client = _FakeClient(
            get_error=WorkspaceClientNetworkError("Connection refused"),
        )
        html = handle_get(
            query_string="note_path=Some%2FNote.md",
            client=client,
            api_base_url="http://127.0.0.1:19999",
        )
        # #3361 (DESIGN_AUDIT.md §3.1 bug B2) — the raw transport error never
        # reaches visible copy; the calm posture copy replaces it.
        assert "Connection refused" not in html
        assert "Can't reach the vault right now" in html
        assert "error" in html.lower() or "Error" in html

    def test_api_base_url_shown_in_output(self) -> None:
        from companion_ui.workspace.serve_dev_page import handle_get

        client = _FakeClient()
        html = handle_get(
            query_string="",
            client=client,
            api_base_url="http://192.168.1.42:18001",
        )
        assert "Server-side runtime" in html
        assert "http://192.168.1.42:18001" not in html


# ---------------------------------------------------------------------------
# Full HTTP round-trip tests
# ---------------------------------------------------------------------------


class TestLiveServer:
    def test_get_root_returns_200(self, live_server_ok) -> None:
        resp = httpx.get(f"http://127.0.0.1:{live_server_ok['port']}/")
        assert resp.status_code == 200

    def test_get_root_has_dev_marker(self, live_server_ok) -> None:
        resp = httpx.get(f"http://127.0.0.1:{live_server_ok['port']}/")
        assert "DEV" in resp.text or "STAGING" in resp.text

    def test_gateway_channel_marker_is_vault_independent(self) -> None:
        client = _FakeClient(
            get_result={
                "state": "vault_selection_required",
                "reason": "no_vault_bound",
                "recent_vaults": [],
                "actions": [],
            }
        )
        server, port = _start_server(
            client,
            "http://127.0.0.1:18002",
            runtime_channel="test",
            runtime_git_sha="a" * 40,
        )
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/", timeout=5.0)
        finally:
            server.shutdown()
            server.server_close()

        assert resp.status_code == 200
        assert '<meta name="pkm-runtime-channel" content="test">' in resp.text
        assert f'<meta name="pkm-runtime-git-sha" content="{"a" * 40}">' in resp.text
        assert 'data-testid="workspace-vault-channel"' not in resp.text

    def test_get_root_has_api_base_url(self, live_server_ok) -> None:
        resp = httpx.get(f"http://127.0.0.1:{live_server_ok['port']}/")
        assert "Server-side runtime" in resp.text
        assert live_server_ok["api_base_url"] not in resp.text

    def test_get_root_has_note_path_input(self, live_server_ok) -> None:
        resp = httpx.get(f"http://127.0.0.1:{live_server_ok['port']}/")
        assert "note_path" in resp.text

    def test_get_with_note_path_renders_note(self, live_server_ok) -> None:
        resp = httpx.get(
            f"http://127.0.0.1:{live_server_ok['port']}/",
            params={"note_path": "Some/Note.md"},
        )
        body = resp.text
        assert "Some Note" in body
        assert "art-123" in body
        assert "sha256-deadbeef" in body
        assert "This is the note body." in body

    def test_get_content_type_is_html(self, live_server_ok) -> None:
        resp = httpx.get(f"http://127.0.0.1:{live_server_ok['port']}/")
        assert "text/html" in resp.headers.get("content-type", "")

    def test_error_state_rendered_on_client_failure(self, live_server_error) -> None:
        resp = httpx.get(
            f"http://127.0.0.1:{live_server_error['port']}/",
            params={"note_path": "Missing/Note.md"},
        )
        assert resp.status_code == 200
        assert "error" in resp.text.lower() or "Error" in resp.text
        # #3361 (DESIGN_AUDIT.md §3.1 bug B2) — the raw transport error never
        # reaches visible copy; the calm posture copy replaces it.
        assert "Connection refused" not in resp.text
        assert "Can't reach the vault right now" in resp.text


# ---------------------------------------------------------------------------
# Boundary / safety checks
# ---------------------------------------------------------------------------


class TestDevServerBoundaries:
    def test_no_direct_vault_file_access_in_module(self) -> None:
        """Architecture guard: serve_dev_page must not access vault files directly."""
        vault_io_calls = {"read_text", "read_bytes", "write_text", "write_bytes"}
        srv_file = (
            pathlib.Path(__file__).resolve().parents[2]
            / "companion-ui"
            / "companion-app"
            / "companion_ui"
            / "workspace"
            / "serve_dev_page.py"
        )
        assert srv_file.exists()
        tree = ast.parse(srv_file.read_text(encoding="utf-8"))
        violations = [
            f"line {node.lineno}: .{node.attr}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr in vault_io_calls
        ]
        assert not violations, f"Unexpected vault I/O calls: {violations}"

    def test_no_named_vaults_as_config_values(self) -> None:
        import companion_ui.workspace.serve_dev_page as mod

        src = pathlib.Path(mod.__file__).read_text(encoding="utf-8")
        # Vault names must not appear as code configuration values.
        # They are allowed only in documentation and comments (ASCII subset).
        tree = ast.parse(src)
        vault_names = {"Nifelheim", "Bifrost", "Midgard"}
        string_violations = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for name in vault_names:
                    if name in node.value:
                        string_violations.append(
                            f"line {node.lineno}: string literal contains {name!r}"
                        )
        assert not string_violations, f"Named vault found in code string: {string_violations}"

    def test_default_bind_is_server_lan(self) -> None:
        from companion_ui.workspace.serve_dev_page import _DEFAULT_HOST

        assert _DEFAULT_HOST == "0.0.0.0"

    def test_default_port_is_8111(self) -> None:
        from companion_ui.workspace.serve_dev_page import _DEFAULT_PORT

        assert _DEFAULT_PORT == 8111

    def test_default_api_base_url_points_at_dev_runtime(self) -> None:
        from companion_ui.workspace.serve_dev_page import _DEFAULT_API_BASE_URL

        assert _DEFAULT_API_BASE_URL == "http://127.0.0.1:18001"


# ---------------------------------------------------------------------------
# Vault identity rendering in safety strip
# ---------------------------------------------------------------------------


class TestVaultIdentityRendering:
    """Safety-strip vault/channel item renders resolved vault name and channel."""

    def _fields_with_vault_identity(
        self,
        vault_name: str = "Niflheim",
        vault_channel: str = "dev",
        vault_provenance: str = "env",
    ) -> dict:
        return {
            "title": "T",
            "note_path": "N.md",
            "artifact_id": "a",
            "content_hash": "h",
            "body": "b",
            "panel_rail": "Panel rail",
            "runtime_vault_name": vault_name,
            "runtime_vault_channel": vault_channel,
            "runtime_vault_provenance": vault_provenance,
        }

    def test_vault_name_rendered_in_safety_strip(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields_with_vault_identity(vault_name="Niflheim"),
        )
        assert 'data-testid="workspace-vault-identity"' in html
        assert "Niflheim" in html

    def test_vault_channel_rendered_in_safety_strip(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields_with_vault_identity(vault_channel="dev"),
        )
        assert 'data-testid="workspace-vault-identity"' in html
        assert ">dev<" in html

    def test_vault_provenance_in_data_attribute(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields_with_vault_identity(vault_provenance="env"),
        )
        assert 'data-vault-provenance="env"' in html

    def test_unresolved_vault_renders_without_crash(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields_with_vault_identity(
                vault_name="unresolved",
                vault_channel="unknown",
                vault_provenance="unresolved",
            ),
        )
        assert 'data-testid="workspace-vault-identity"' in html
        assert "unresolved" in html

    def test_vault_name_with_spaces_rendered_safely(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html

        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields_with_vault_identity(vault_name="Mobile Documents"),
        )
        assert "Mobile Documents" in html
        assert 'data-testid="workspace-vault-identity"' in html


# ---------------------------------------------------------------------------
# Update flow state rendering in safety strip
# ---------------------------------------------------------------------------


class TestUpdateFlowStateRendering:
    """Update flow safety-strip item reflects guard_update_flow_available."""

    def _html(self, update_flow_available: bool = False, **extra) -> str:
        from companion_ui.workspace.serve_dev_page import render_index_html
        fields = {
            "title": "T",
            "note_path": "N.md",
            "artifact_id": "a",
            "content_hash": "h",
            "body": "b",
            "guard_update_flow_available": update_flow_available,
            **extra,
        }
        return render_index_html(api_base_url="http://127.0.0.1:18001", fields=fields)

    def test_update_flow_item_present(self) -> None:
        assert 'data-testid="workspace-update-flow-state"' in self._html()

    def test_update_flow_disabled_still_allows_direct_editing(self) -> None:
        # When the Canvas-mediated update flow is off, the old "Editing is not
        # enabled in this workspace" absence card is no longer shown — direct
        # human editing is always available via the note's own Read/Edit editor.
        html = self._html(update_flow_available=False)
        assert 'data-update-flow="disabled"' not in html
        assert "Editing is not enabled in this workspace" not in html
        assert 'data-testid="workspace-note-source-editor"' in html
        assert 'data-testid="workspace-note-edit-toggle"' in html

    def test_update_flow_shows_available_when_true(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'data-update-flow="available"' in html
        assert ">available<" in html


# ---------------------------------------------------------------------------
# Vault note browser overlay
# ---------------------------------------------------------------------------


class TestVaultBrowserOverlay:
    """Browse-vault button and overlay are present in rendered HTML."""

    def _html(self, **kw) -> str:
        from companion_ui.workspace.serve_dev_page import render_index_html
        return render_index_html(api_base_url="http://127.0.0.1:18001", **kw)

    def test_browse_button_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browse-button"' in html

    def test_browse_overlay_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-overlay"' in html

    def test_browse_list_element_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-list"' in html

    def test_browse_search_input_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-search"' in html

    def test_browse_close_button_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-close"' in html

    def test_browser_identity_element_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-identity"' in html

    def test_browse_vault_uses_same_origin_route_not_runtime_localhost(self) -> None:
        html = self._html()
        assert "127.0.0.1:18001" not in html
        assert "var url = '/api/companion/vault/notes'" in html
        assert "/api/companion/vault/notes" in html

    def test_vault_browser_status_element_present(self) -> None:
        html = self._html()
        assert 'data-testid="vault-browser-status"' in html


class TestSameOriginProxyRoutes:
    """Browser-facing routes proxy to the runtime server-side."""

    def test_vault_notes_proxy_uses_server_side_client(self) -> None:
        payload = {
            "notes": [{"path": "Inbox/A.md", "title": "A"}],
            "vault_identity": {"vault_name": "dev", "channel": "local-dev"},
        }
        client = _FakeClient(get_result=payload)
        server, port = _start_server(client, "http://127.0.0.1:18001")
        try:
            resp = httpx.get(
                f"http://127.0.0.1:{port}/api/companion/vault/notes",
                params={"q": "Inbox"},
            )
        finally:
            server.shutdown()

        assert resp.status_code == 200
        assert resp.json() == payload
        assert client.get_calls == [("/api/companion/vault/notes", {"q": "Inbox"})]

    def test_vault_browse_proxy_uses_server_side_client(self) -> None:
        # #2565: the visual folder browser's listing fetch must be proxied to the
        # runtime via the server-side client (same-origin), not 404'd by the UI
        # server — otherwise the Browse row enters filesystem mode but the first
        # listing fails, leaving fresh installs unable to bind a vault visually.
        payload = {
            "path": "/vaults",
            "base": "/vaults",
            "is_vault": False,
            "parent": None,
            "breadcrumb": [{"name": "vaults", "path": "/vaults"}],
            "entries": [{"name": "Niflheim", "path": "/vaults/Niflheim", "is_vault": True}],
            "truncated": False,
        }
        client = _FakeClient(get_result=payload)
        server, port = _start_server(client, "http://127.0.0.1:18001")
        try:
            resp = httpx.get(
                f"http://127.0.0.1:{port}/api/companion/vault/browse",
                params={"path": "/vaults"},
            )
        finally:
            server.shutdown()

        assert resp.status_code == 200
        assert resp.json() == payload
        assert client.get_calls == [("/api/companion/vault/browse", {"path": "/vaults"})]

    def test_vault_browse_proxy_forwards_client_auth_context(self) -> None:
        # #2565 security: the browse route is require_loopback_or_api_key-gated
        # and enumerates folder names, so the proxy must forward the originating
        # client's auth context (X-API-Key / X-Forwarded-For) — otherwise a remote
        # client reaching the LAN-bound UI is laundered into loopback and can
        # enumerate folders even when API-key auth should reject it.
        client = _FakeClient(get_result={"entries": []})
        server, port = _start_server(client, "http://127.0.0.1:18001")
        try:
            httpx.get(
                f"http://127.0.0.1:{port}/api/companion/vault/browse",
                params={"path": "/vaults"},
                headers={"X-API-Key": "uat-secret"},
            )
        finally:
            server.shutdown()

        assert client.get_headers, "browse proxy recorded no forwarded headers"
        forwarded = client.get_headers[-1]
        assert forwarded.get("X-API-Key") == "uat-secret"
        assert "X-Forwarded-For" in forwarded

    def test_vault_notes_proxy_returns_structured_runtime_error(self) -> None:
        client = _FakeClient(get_error=WorkspaceClientNetworkError("Connection refused"))
        server, port = _start_server(client, "http://127.0.0.1:19999")
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/api/companion/vault/notes")
        finally:
            server.shutdown()

        assert resp.status_code == 502
        data = resp.json()
        assert data["error"] == "runtime_unavailable"
        assert "Verify the Companion runtime API" in data["next_step"]


# ---------------------------------------------------------------------------
# Body edit panel rendering
# ---------------------------------------------------------------------------


class TestBodyEditPanelRendering:
    """Body edit panel renders based on update_flow_available."""

    def _fields(self, update_flow_available: bool = False, note_path: str = "N.md") -> dict:
        return {
            "title": "T",
            "note_path": note_path,
            "artifact_id": "a",
            "content_hash": "h",
            "body": "b",
            "guard_update_flow_available": update_flow_available,
        }

    def _html(self, update_flow_available: bool = False) -> str:
        from companion_ui.workspace.serve_dev_page import render_index_html
        return render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields(update_flow_available=update_flow_available),
        )

    def test_edit_panel_present_when_flow_available(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'data-testid="workspace-body-edit-panel"' in html
        assert 'data-update-flow="available"' in html

    def test_no_canvas_composer_nag_when_flow_off(self) -> None:
        # The Canvas-mediated composer's "edit disabled" absence card is gone;
        # direct editing is available instead (see TestUpdateFlowStateRendering).
        html = self._html(update_flow_available=False)
        assert 'data-update-flow="disabled"' not in html
        assert 'data-testid="workspace-note-source-editor"' in html

    def test_textarea_present_when_flow_available(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'data-testid="workspace-body-edit-textarea"' in html

    def test_submit_button_present_when_flow_available(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'data-testid="workspace-body-edit-submit"' in html

    def test_status_div_present_when_flow_available(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'data-testid="workspace-body-edit-status"' in html

    def test_body_editor_uses_same_origin_route_not_runtime_localhost(self) -> None:
        html = self._html(update_flow_available=True)
        assert "127.0.0.1:18001" not in html
        assert "fetch('/api/companion/workspace/body'" in html
        assert "/api/companion/workspace/body" in html

    def test_note_path_in_textarea_data_attribute(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields=self._fields(update_flow_available=True, note_path="Inbox/Todo.md"),
        )
        assert 'data-note-path="Inbox/Todo.md"' in html

    def test_codemirror_container_present_when_flow_available(self) -> None:
        html = self._html(update_flow_available=True)
        assert 'id="body-edit-codemirror"' in html
        assert 'class="body-edit-codemirror"' in html

    def test_codemirror_raw_body_in_data_attribute(self) -> None:
        from companion_ui.workspace.serve_dev_page import render_index_html
        html = render_index_html(
            api_base_url="http://127.0.0.1:18001",
            fields={**self._fields(update_flow_available=True), "body": "# Hello\n\nWorld"},
        )
        assert "data-raw-body=" in html
        assert "# Hello" in html

    def test_codemirror_loaded_from_self_hosted_bundle(self) -> None:
        # The editor loads from a same-origin vendored bundle via a *dynamic*
        # import(), not a DCL-gating static import from the esm.sh CDN (#2884).
        # Dedicated coverage: test_editor_bundle_self_hosted.py.
        from companion_ui.workspace.serve_dev_page import CODEMIRROR_MODULE_URL

        html = self._html(update_flow_available=True)
        assert 'type="module"' in html
        assert "esm.sh/codemirror" not in html
        assert f"await import('{CODEMIRROR_MODULE_URL}')" in html
        assert "_cmView" in html

    def test_body_editor_reads_from_cmview_when_editor_mounted(self) -> None:
        html = self._html(update_flow_available=True)
        # The Canvas composer reads from the live _cmView when CodeMirror mounted,
        # falling back to the plain-textarea value only when the bundle was
        # unreachable (offline degrade). (The separate direct human editor reads
        # its own plain <textarea>.value — that is the noteEditor, not bodyEditor.)
        assert "window._cmView" in html
        assert "window._cmView.state.doc.toString()" in html
        assert "newBody = window._cmView.state.doc.toString();" in html
        # Offline degrade: read the injected fallback textarea when _cmView absent.
        assert "window._cmFallbackTextarea" in html

    def test_submit_guards_against_uninitialized_editor(self) -> None:
        html = self._html(update_flow_available=True)
        # submit() must bail out (not post) when neither the editor nor the
        # offline fallback textarea is available.
        assert "Editor not ready" in html
        # the old always-empty fallback path must not exist
        assert "_cmView ? window._cmView.state.doc.toString() : ''" not in html

    def test_codemirror_absent_when_flow_disabled(self) -> None:
        html = self._html(update_flow_available=False)
        assert 'id="body-edit-codemirror"' not in html


@pytest.mark.parametrize(
    "capture_path",
    [
        "/api/companion/capture",
        # The browser posts to these two (scoped_session.py), never to the path above (#7190).
        "/api/companion/capture/compatibility",
        "/api/companion/capture/scoped",
    ],
)
@pytest.mark.parametrize("capture_timeout", ["0.8", "0.25"])
def test_capture_uses_dedicated_transport_budget(
    monkeypatch, capture_timeout, capture_path
) -> None:
    test_managed_timeout_admits_bounded_slow_runtime(
        monkeypatch, "0.25", 0.4, 200, capture_timeout_seconds=capture_timeout,
        capture_path=capture_path,
    )
