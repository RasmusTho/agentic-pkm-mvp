"""An action that nothing carries out is recorded, never shown as done (#7191)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from app.agents.panel.agent import handle_note_update
from app.agents.panel_agent.runtime import PanelRuntimeResult, execute_panel_intent
from app.events.panel import (
    NoteRef,
    PanelActionMapping,
    PanelInfo,
    PanelIntentAction,
    PanelIntentEvent,
    PanelIntentPayload,
)
from app.receipts.artifact_receipts import ArtifactReceiptTarget, receipts_for_artifacts
from app.settings.panel_actions import load_panel_action_mappings

ARCHIVE = PanelActionMapping(
    id="note.archive", intent_type="archival", downstream_event="note.archive"
)
MOVE = PanelActionMapping(
    id="note.move.workbench",
    intent_type="zone_move",
    downstream_event="note.move.workbench",
    trust_verb="APPLY",
)


@pytest.fixture()
def note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    path = tmp_path / "vault" / "note.md"
    path.parent.mkdir()
    path.write_text("# Note\n\nBody.\n", encoding="utf-8")
    return path


def _run(note: Path, label: str, mapping: PanelActionMapping) -> PanelRuntimeResult:
    return execute_panel_intent(
        PanelIntentEvent(
            payload=PanelIntentPayload(
                # A fresh identity: what a note has run before is remembered by the process.
                note=NoteRef(uuid=str(uuid4()), path=note.name),
                panel=PanelInfo(panel_id="panel", instruction=""),
                actions=[
                    PanelIntentAction(
                        id=f"id-{mapping.id}", label=label, checked=True, mapping=mapping
                    )
                ],
            )
        ),
        vault_root=note.parent,
    )


def test_unhandled_action_is_recorded_without_a_check_mark(note: Path) -> None:
    result = _run(note, "Archive this note", ARCHIVE)

    assert [a.status for a in result.actions] == ["logged"]
    assert result.downstream_state == "not_required"
    text = note.read_text(encoding="utf-8")
    assert "ℹ️ Archive this note (recorded only, nothing was done, " in text
    assert "✅" not in text


def test_action_with_a_receiver_is_still_shown_as_queued(note: Path) -> None:
    result = _run(note, "Move this note to Workbench", MOVE)

    assert result.downstream_state == "queued"
    text = note.read_text(encoding="utf-8")
    assert "⏳ Move this note to Workbench (queued, " in text
    assert "recorded only" not in text


def test_watcher_path_records_unhandled_action_without_a_check_mark() -> None:
    mappings = load_panel_action_mappings(Path("docs/settings/panel-actions.md"))

    def after_ticking(label: str) -> str:
        panel = f"%% AI:Start %%\n## AI-åtgärder\n- [ ] {label}\n%% AI:End %%\n"
        return handle_note_update(
            note_id=str(uuid4()),
            old_markdown=panel,
            new_markdown=panel.replace("[ ]", "[x]"),
            action_mappings=mappings,
            persist_executed_ids=False,
        ).updated_markdown

    unhandled = after_ticking("Archive this note")
    assert "ℹ️ Archive this note (recorded only, nothing was done)" in unhandled
    assert "✅" not in unhandled

    # A promotion has a receiver, so its line is unchanged.
    assert "✅ Make this note evergreen" in after_ticking("Make this note evergreen")


def test_unhandled_action_receipt_state_is_recorded(note: Path, tmp_path: Path) -> None:
    _run(note, "Archive this note", ARCHIVE)

    target = ArtifactReceiptTarget(note_path=note.name, artifact_uuid=None)
    [rows] = receipts_for_artifacts(
        [target], vault_root=note.parent, outbox_path=tmp_path / "outbox.jsonl"
    ).values()

    assert [(r["status"], r["state"]) for r in rows] == [("logged", "recorded")]
