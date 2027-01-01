"""An opened note becomes the place Companion offers to return to (#7206)."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.api.routes.companion as companion
from app.api.app import app
from app.orientation import leave_point_cursor as cursor
from tests.api._vault_test_helpers import bind_initialized_vault

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


@pytest.fixture()
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    bind_initialized_vault(monkeypatch, root, name="Synthetic", channel="test", store_dir=tmp_path)
    monkeypatch.setenv("LEAVE_POINT_TRACE_DB", str(tmp_path / "leave.sqlite3"))
    monkeypatch.delenv("CANVAS_ENABLED", raising=False)
    (root / "first.md").write_text(f"---\nuuid: {FIRST}\n---\n# First\n\nBody.\n", encoding="utf-8")
    (root / "second.md").write_text(f"---\nuuid: {SECOND}\n---\n# Second\n\nBody.\n", encoding="utf-8")
    (root / "plain.md").write_text("# No identity\n\nBody.\n", encoding="utf-8")
    return root


@pytest.fixture()
def api(vault: Path) -> TestClient:
    return TestClient(app)


def _open(api: TestClient, note: str) -> dict[str, Any]:
    response = api.post("/api/companion/note/opened", json={"note_path": note})
    assert response.status_code == 200, response.text
    return response.json()


def _leave_point(api: TestClient) -> dict[str, Any]:
    return api.get("/api/companion/orientation").json()["leave_point"]


def _rows() -> int:
    with sqlite3.connect(cursor._db_path()) as conn:
        return conn.execute("SELECT count(*) FROM leave_point_trace_events").fetchone()[0]


def test_the_last_opened_note_is_the_leave_point(api: TestClient) -> None:
    assert _leave_point(api)["status"] == "absent"

    assert _open(api, "first.md") == {"captured": True}
    leave = _leave_point(api)
    assert leave["status"] == "present"
    assert leave["artifact_ref"]["artifact_uuid"] == FIRST
    assert leave["artifact_ref"]["logical_ref"] == "first.md"
    assert leave["source_ref"]["kind"] == "artifact_activation"

    _open(api, "second.md")
    assert _leave_point(api)["artifact_ref"]["artifact_uuid"] == SECOND


def test_reading_a_note_does_not_move_the_leave_point(api: TestClient) -> None:
    _open(api, "first.md")
    assert api.get("/api/companion/workspace", params={"note_path": "second.md"}).status_code == 200
    assert _leave_point(api)["artifact_ref"]["artifact_uuid"] == FIRST
    assert _rows() == 1


def test_saving_a_note_keeps_its_leave_point_current(api: TestClient, vault: Path) -> None:
    _open(api, "first.md")
    saved = api.post(
        "/api/companion/note/save", json={"note_path": "first.md", "new_body": "# First\n\nMy edit.\n"}
    )
    assert saved.status_code == 200, saved.text
    assert _leave_point(api)["status"] == "present"

    # A change from somewhere else is still reported as a change.
    (vault / "first.md").write_text(f"---\nuuid: {FIRST}\n---\n# First\n\nOther.\n", encoding="utf-8")
    assert _leave_point(api)["status"] == "stale"


def test_a_note_that_cannot_be_found_again_is_not_captured(api: TestClient) -> None:
    _open(api, "first.md")
    assert _open(api, "plain.md") == {"captured": False}
    assert _leave_point(api)["artifact_ref"]["artifact_uuid"] == FIRST
    assert api.post("/api/companion/note/opened", json={"note_path": "gone.md"}).status_code == 404
    assert api.post("/api/companion/note/opened", json={"note_path": "../x.md"}).status_code >= 400
    assert _rows() == 1


def test_a_failed_capture_never_fails_the_user(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_: Any) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(companion, "capture_note_leave_point", broken)
    assert _open(api, "first.md") == {"captured": False}
    saved = api.post(
        "/api/companion/note/save", json={"note_path": "first.md", "new_body": "# First\n\nMy edit.\n"}
    )
    assert saved.status_code == 200, saved.text
    assert "My edit." in (vault / "first.md").read_text(encoding="utf-8")


def test_capture_removes_rows_past_the_maximum_lifetime(api: TestClient) -> None:
    def captured(age: timedelta) -> None:
        cursor.capture_leave_point_cursor(
            vault_id="Synthetic", channel="test", artifact_uuid=SECOND,
            source_kind="artifact_activation", source_ref_id="second.md",
            capture_reason="artifact_focus", captured_at=cursor._now() - age,
        )

    captured(cursor.MAX_TTL + timedelta(minutes=1))
    assert _rows() == 1
    captured(cursor.MAX_TTL - timedelta(minutes=1))
    assert _rows() == 1  # the row past its lifetime is gone
    _open(api, "first.md")
    assert _rows() == 2  # the row within its lifetime stays


@pytest.mark.parametrize("carrier", ["X-Active-Context-Session", "X-Active-Context-Override"])
def test_a_scoped_selection_is_still_refused(api: TestClient, carrier: str) -> None:
    refused = api.post(
        "/api/companion/note/opened", json={"note_path": "first.md"}, headers={carrier: "scoped"}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "capability_not_ready"
    assert not cursor._db_path().exists()
