"""Opening a note in the served page makes the start page offer it again (#7206)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from companion_ui.workspace.scoped_session import scoped_session_script
from companion_ui.workspace.serve_dev_page import make_handler
from companion_ui.workspace.workspace_http_client import WorkspaceClientHTTPError
from tests.companion_ui.rendered_html import elements_with_test_id, script_texts

NOTE = "Projects/Solar 'panels' </script>.md"


class _ApiClient:
    """The page server's runtime client, answered by the real API in this process."""

    def __init__(self, api: TestClient) -> None:
        self._api = api
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def _json(self, response: Any) -> Any:
        if response.status_code >= 400:
            raise WorkspaceClientHTTPError(response.status_code, response.text)
        return response.json()

    def get(self, url: str, *, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self._json(self._api.get(url, params=params))

    def post(self, url: str, *, json: dict[str, Any], **_: Any) -> Any:
        if url.startswith("/api/companion/note/"):
            self.posts.append((url, json))
        return self._json(self._api.post(url, json=json))


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, product_model_access_gateway: Any) -> _ApiClient:
    import app.api.routes.companion as companion
    from app.api.app import app
    from tests.api._vault_test_helpers import bind_initialized_vault

    vault = tmp_path / "vault"
    vault.mkdir()
    bind_initialized_vault(monkeypatch, vault, name="Synthetic", channel="test", store_dir=tmp_path)
    monkeypatch.setattr(companion, "_configured_vault_name", lambda: "Synthetic")
    monkeypatch.setenv("LEAVE_POINT_TRACE_DB", str(tmp_path / "leave.sqlite3"))
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    note = vault / NOTE
    note.parent.mkdir(parents=True)
    note.write_text(
        "---\nuuid: 11111111-1111-4111-8111-111111111111\n---\n# Solar panels\n\n"
        + "".join(f"Paragraph {n} about the roof.\n\n" for n in range(120)),
        encoding="utf-8",
    )
    return _ApiClient(TestClient(app))


@pytest.fixture()
def page_url(client: _ApiClient) -> Iterator[str]:
    server: HTTPServer = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_handler(client=client, api_base_url="http://127.0.0.1:18002"),  # type: ignore[arg-type]
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _calls_from(script: str, run: str) -> list[dict[str, Any]]:
    """Run page script in Node and return the requests that it sends."""
    setup = """
var calls = [], listeners = {};
global.window = {location: {href: 'http://page.test/', origin: 'http://page.test'},
  addEventListener: function(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  fetch: function(url, options) {
    calls.push({path: String(url), method: options.method, body: options.body,
      headers: Object.fromEntries(new Headers(options.headers))});
    return Promise.resolve(new Response('{"detail":{"error":"reselection_required"}}', {status: 409}));
  }};
global.document = {cookie: '', querySelector: function() { throw new Error('asked for a vault again'); }};
"""
    done = "\nglobal.fetch = window.fetch;\n" + run + "\nsetTimeout(function() { console.log(JSON.stringify(calls)); }, 20);"
    code = setup + script + done
    result = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


SHOW = "(listeners.pageshow || []).forEach(function(fn) { fn({}); });"


def test_opening_a_note_makes_the_start_page_offer_it(client: _ApiClient, page_url: str) -> None:
    start = httpx.get(page_url + "/", timeout=30).text
    assert elements_with_test_id(start, "reentry-resume-line-link") == []

    opened = httpx.get(page_url + "/workspace", params={"note_path": NOTE}, timeout=30)
    assert opened.status_code == 200
    # Serving the page is a read. Only the page's own script reports the note.
    assert client.posts == []
    [script] = [s for s in script_texts(opened.text) if "/note/opened'" in s and "pageshow" in s]
    [call] = _calls_from(script, SHOW)
    assert (call["path"], call["method"]) == ("/api/companion/note/opened", "POST")

    answer = httpx.post(page_url + call["path"], content=call["body"], headers=call["headers"], timeout=30)
    assert answer.status_code == 200 and answer.json() == {"captured": True}
    assert client.posts == [("/api/companion/note/opened", {"note_path": NOTE})]

    start = httpx.get(page_url + "/", timeout=30).text
    [link] = elements_with_test_id(start, "reentry-resume-line-link")
    assert link["data-note-path"] == NOTE
    # The quick note stays on the start page, with the dialog that saves it.
    assert len(elements_with_test_id(start, "orienting-capture-input")) == 1
    assert len(elements_with_test_id(start, "capture-modal")) == 1


def test_opened_note_uses_the_documents_write_proof() -> None:
    send = "window.fetch('/api/companion/note/opened', {method: 'POST', body: '{}', headers: {'Content-Type': 'application/json'}});"

    [unproven] = script_texts(scoped_session_script(None))
    [plain] = _calls_from(unproven, send)
    assert plain["path"] == "/api/companion/note/opened"
    assert "x-compatibility-write-precondition" not in plain["headers"]

    for scoped in (False, True):
        [script] = script_texts(scoped_session_script("proof.signature", scoped_document=scoped))
        [proven] = _calls_from(script, send)
        assert proven["path"] == "/api/companion/note/opened/compatibility"
        assert proven["headers"]["x-compatibility-write-precondition"] == "proof.signature"
        assert proven["headers"]["content-type"] == "application/json"


def _check_quick_note(page: Any, field: str) -> None:
    """The quick note opens from its field and the keyboard, and closes again."""
    from playwright.sync_api import expect

    box, modal = page.get_by_test_id(field), page.get_by_test_id("capture-modal")
    expect(box).to_be_visible()
    for open_it in (box.click, lambda: box.press("Enter"), lambda: page.keyboard.press("ControlOrMeta+n")):
        open_it()
        expect(modal).to_be_visible()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()
        page.wait_for_timeout(100)  # it used to open again when the field got the focus back
        expect(modal).to_be_hidden()
    box.press("M")
    page.keyboard.type("ilk")
    expect(modal.get_by_test_id("capture-input")).to_have_value("Milk")
    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()


def test_return_to_the_note_in_a_browser(client: _ApiClient, page_url: str) -> None:
    if os.environ.get("COMPANION_UI_BROWSER_TESTS") != "1":
        pytest.skip("browser test; set COMPANION_UI_BROWSER_TESTS=1")
    from playwright.sync_api import expect, sync_playwright
    from tests.companion_ui.browser_runtime_harness import install_offline_esm_routes
    from tests.companion_ui.test_overlay_history_browser import _launch

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            context = browser.new_context()
            install_offline_esm_routes(context)
            page = context.new_page()
            page.goto(page_url + "/")
            _check_quick_note(page, "cold-start-capture-input")
            with page.expect_response("**/api/companion/note/opened") as opened:
                page.goto(page_url + "/workspace?note_path=" + quote(NOTE, safe=""))
            assert opened.value.ok
            page.goto(page_url + "/")
            link = page.get_by_test_id("reentry-resume-line-link")
            expect(link).to_be_visible()
            if shot := os.environ.get("NOTE_OPEN_SCREENSHOT"):
                page.screenshot(path=shot)
            _check_quick_note(page, "orienting-capture-input")
            link.click()
            expect(page.get_by_test_id("workspace-note-rendered")).to_contain_text("Paragraph 1 about")
        finally:
            browser.close()
    assert {path for path, _ in client.posts} == {"/api/companion/note/opened"}
