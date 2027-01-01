"""The Review list in the served Companion page, backed by the real API (#7191)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import pytest

from app.write_guard import DEFAULT_WRITE_GUARD, WritesBlockedError
from companion_ui.workspace.serve_dev_page import make_handler
from companion_ui.workspace.workspace_http_client import WorkspaceClientHTTPError
from tests.api._review_flow import ITEM_ID, ReviewFlow, make_review_flow
from tests.companion_ui.rendered_html import elements_with_test_id


class _ApiClient:
    """The page server's runtime client, answered by the real API in this process."""

    def __init__(self, flow: ReviewFlow) -> None:
        self._api = flow.api

    def _json(self, response: Any) -> Any:
        if response.status_code >= 400:
            raise WorkspaceClientHTTPError(response.status_code, response.text)
        return response.json()

    def get(self, url: str, *, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self._json(self._api.get(url, params=params))

    def post(self, url: str, *, json: dict[str, Any], **_: Any) -> Any:
        return self._json(self._api.post(url, json=json))


@pytest.fixture()
def flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, product_model_access_gateway: Any
) -> ReviewFlow:
    return make_review_flow(tmp_path, monkeypatch)


@pytest.fixture()
def page_url(flow: ReviewFlow) -> Iterator[str]:
    server: HTTPServer = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_handler(client=_ApiClient(flow), api_base_url="http://127.0.0.1:18002"),  # type: ignore[arg-type]
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _workspace(page_url: str) -> str:
    response = httpx.get(f"{page_url}/workspace", params={"note_path": "note.md"}, timeout=30)
    assert response.status_code == 200
    return response.text


def test_done_button_completes_the_item_through_the_served_page(
    flow: ReviewFlow, page_url: str
) -> None:
    flow.approve()

    html = _workspace(page_url)
    [button] = elements_with_test_id(html, "commitment-done")
    assert button["aria-label"] == "Done reviewing Solar panels"
    [link] = elements_with_test_id(html, "commitment-target-link")
    assert link["href"] == "/workspace?note_path=note.md"

    done = httpx.post(page_url + button["data-api-path"], json={}, timeout=30)

    assert done.status_code == 200, done.text
    assert done.json()["state"] == "done"
    assert flow.review_list() == []
    assert elements_with_test_id(_workspace(page_url), "commitment-done") == []


def test_only_items_the_runtime_lets_the_owner_complete_get_a_button() -> None:
    from companion_ui.workspace.real_note_workspace_dev_page import _commitment_item_from_raw
    from companion_ui.workspace.serve_dev_page import _render_commitment_item

    def rendered(**raw: Any) -> str:
        item = _commitment_item_from_raw(
            {"commitment_id": "a", "kind": "review_return", "summary": "S", **raw},
            family="review-cycle",
            index=0,
        )
        assert item is not None
        return _render_commitment_item(item)

    assert "commitment-done" in rendered(can_complete=True)
    for undeclared in ({}, {"can_complete": False}, {"can_complete": "yes"}):
        assert "<button" not in rendered(**undeclared)


def test_approve_and_done_in_a_browser(
    flow: ReviewFlow, page_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("COMPANION_UI_BROWSER_TESTS") != "1":
        pytest.skip("browser test; set COMPANION_UI_BROWSER_TESTS=1")
    from playwright.sync_api import expect, sync_playwright
    from tests.companion_ui.browser_runtime_harness import install_offline_esm_routes
    from tests.companion_ui.test_overlay_history_browser import _launch

    queued = flow.api.post(
        "/api/companion/vault-browser/actions/queue-review", json={"note_path": "note.md"}
    )
    assert queued.status_code == 200
    flow.pass_same_turn_limit()

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            context = browser.new_context()
            install_offline_esm_routes(context)
            page = context.new_page()
            page.goto(f"{page_url}/workspace?note_path=note.md", wait_until="domcontentloaded")
            rail = page.get_by_test_id("workspace-agent-rail")
            expect(rail.get_by_test_id("commitment-item")).to_have_count(0)

            # Approving shows the note on the list at once, without a reload.
            rail.locator(
                '[data-testid="workspace-panel-action"][data-panel-action="confirm"]'
            ).click()
            item = rail.locator(f'[data-commitment-id="{ITEM_ID}"]')
            expect(item).to_be_visible()
            count = rail.get_by_test_id("commitment-group-count-review-cycle")
            expect(count).to_have_text("1")
            # ... and the line that said there was nothing on it is gone.
            expect(rail.get_by_test_id("rail-resting-commitments")).to_have_count(0)

            # A refusal is explained in place and can be tried again.
            def blocked(action: str) -> None:
                raise WritesBlockedError(state="safe_mode", reason="maintenance", action=action)

            button = item.get_by_role("button", name="Done reviewing Solar panels")
            with monkeypatch.context() as fault:
                fault.setattr(DEFAULT_WRITE_GUARD, "assert_writes_allowed", blocked)
                button.click()
                expect(item.get_by_test_id("commitment-done-status")).to_contain_text("maintenance")
            expect(button).to_be_enabled()
            expect(count).to_have_text("1")

            button.click()
            expect(item.get_by_test_id("commitment-done-status")).to_have_text(
                "Done. Off your Review list."
            )
            expect(button).to_have_count(0)
            expect(count).to_have_text("0")
            if shot := os.environ.get("REVIEW_LIST_SCREENSHOT"):
                rail.screenshot(path=shot)

            page.reload(wait_until="domcontentloaded")
            expect(page.locator(f'[data-commitment-id="{ITEM_ID}"]')).to_have_count(0)
        finally:
            browser.close()
    assert flow.review_list() == []
