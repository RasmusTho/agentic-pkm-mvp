"""Drive "Queue for review" through the real API in one isolated vault (#7191)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.panel.confirmation as confirmation
from app.api.app import app
from app.vault.manager import VaultContext
from tests.api._vault_test_helpers import bind_initialized_vault

NOTE_UUID = "11111111-1111-4111-8111-111111111111"
ITEM_ID = f"review-return-{NOTE_UUID}"
NOTE = f"---\nuuid: {NOTE_UUID}\ntitle: Solar panels\n---\n# Solar panels\n\nBody.\n"


class ReviewFlow:
    """One isolated vault driven through the real API."""

    def __init__(self, vault: Path, outbox: Path, advance_clock: Callable[[], None]) -> None:
        self.vault = vault
        self.outbox = outbox
        self.api = TestClient(app)
        self.context = VaultContext(status="selected", active_vault_path=str(vault))
        # A proposal cannot be approved in the same turn it was made.
        self.pass_same_turn_limit = advance_clock
        self._keys = 0

    def approve(self, note_path: str = "note.md") -> dict[str, Any]:
        confirmed = self.confirm_response(note_path)
        assert confirmed.status_code == 200, confirmed.text
        return confirmed.json()

    def confirm_response(self, note_path: str = "note.md") -> Any:
        queued = self.api.post(
            "/api/companion/vault-browser/actions/queue-review", json={"note_path": note_path}
        )
        assert queued.status_code == 200, queued.text
        self.pass_same_turn_limit()
        self._keys += 1
        return self.api.post(
            "/api/panel/confirm",
            json={
                "proposal_id": queued.json()["proposal_id"],
                "artifact_id": queued.json()["artifact_id"],
                "action": "confirm",
                "idempotency_key": f"approve-{self._keys}",
            },
        )

    def review_list(self, note_path: str = "note.md") -> list[dict[str, Any]]:
        response = self.api.get("/api/companion/workspace", params={"note_path": note_path})
        assert response.status_code == 200, response.text
        return response.json()["runtime"]["commitments"]["review_return"]

    def note_receipts(self, note_path: str = "note.md") -> list[dict[str, Any]]:
        response = self.api.get("/api/companion/vault-browser")
        assert response.status_code == 200, response.text
        note = next(n for n in response.json()["notes"] if n["note_path"] == note_path)
        return note.get("receipts") or []

    def done(self, item_id: str = ITEM_ID) -> Any:
        return self.api.post(f"/api/companion/commitments/{item_id}/complete")

    def note_text(self, note_path: str = "note.md") -> str:
        return (self.vault / note_path).read_text(encoding="utf-8")

    def events(self, name: str) -> list[dict[str, Any]]:
        rows = [json.loads(line) for line in self.outbox.read_text().splitlines() if line.strip()]
        return [row for row in rows if row.get("event") == name]


def make_review_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReviewFlow:
    vault = tmp_path / "vault"
    vault.mkdir()
    bind_initialized_vault(monkeypatch, vault, channel="test", store_dir=tmp_path)
    (vault / "note.md").write_text(NOTE, encoding="utf-8")
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(outbox))
    monkeypatch.setenv("LEAVE_POINT_TRACE_DB", str(tmp_path / "leave.sqlite3"))
    store = confirmation.ProposalStore(tmp_path / "panel.sqlite3")
    idempotency = confirmation.ConfirmIdempotencyStore(tmp_path / "panel.sqlite3")
    monkeypatch.setattr(confirmation, "_proposal_store", store)
    monkeypatch.setattr(confirmation, "_idempotency_store", idempotency)
    monkeypatch.setattr(
        confirmation, "_service", confirmation.PanelConfirmationService(store, idempotency)
    )
    real_time = confirmation.time.time
    offset = {"seconds": 0.0}
    monkeypatch.setattr(confirmation.time, "time", lambda: real_time() + offset["seconds"])

    def advance() -> None:
        offset["seconds"] += confirmation.SAME_TURN_TTL_SECONDS + 1

    return ReviewFlow(vault, outbox, advance)
