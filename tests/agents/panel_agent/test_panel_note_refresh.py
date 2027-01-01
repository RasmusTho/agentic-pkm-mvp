"""Refreshing a scanned note must hand the store metadata it can write as JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agents.panel_agent import execution

NOTE_UUID = "00000000-0000-0000-0000-000000000042"


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        ("2027-01-01", "2027-01-01"),
        ("2027-01-01T05:56:10Z", "2027-01-01T05:56:10+00:00"),
    ],
)
def test_refresh_stores_unquoted_dates_as_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, written: str, stored: str
) -> None:
    saved: list[dict] = []

    class _JsonStore:
        def get_object(self, _uuid: str) -> None:
            return None

        def save_object(self, obj, **_kwargs) -> None:  # noqa: ANN001
            # The Postgres store serializes the payload exactly like this.
            saved.append(json.loads(json.dumps(obj.payload)))

    monkeypatch.setattr(execution, "ObjectStore", _JsonStore)
    raw_text = (
        f"---\nuuid: {NOTE_UUID}\ncreated: {written}\n"
        f"agent_provenance:\n  written_at: {written}\n---\nBody\n"
    )
    note = tmp_path / "note.md"
    note.write_text(raw_text, encoding="utf-8")

    execution.refresh_panel_note_object(
        note_uuid=NOTE_UUID,
        note_path=note,
        raw_text=raw_text,
        trace_id="t",
        vault_root=tmp_path,
    )

    assert saved[0]["frontmatter"] == {
        "uuid": NOTE_UUID,
        "created": stored,
        "agent_provenance": {"written_at": stored},
    }
    assert saved[0]["raw_text"] == raw_text
