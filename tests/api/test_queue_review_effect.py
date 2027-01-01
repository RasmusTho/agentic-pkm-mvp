"""Approving "Queue for review" puts the note on the Review list, and Done takes it off (#7191).

Everything here goes through the real routes: queue, confirm, the workspace that shows the
list, the Daily Briefing that reads it, and Done.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import app.agents.panel_agent.graph as panel_graph
import app.agents.panel_agent.runtime as panel_runtime
import app.panel.confirmation as confirmation
from app.briefing import compose
from app.domain.commitments import CommitmentRecord
from app.events.panel import (
    NoteRef,
    PanelActionMapping,
    PanelInfo,
    PanelIntentAction,
    PanelIntentEvent,
    PanelIntentPayload,
)
from app.knowledge.contracts import NoteLocator, WriteReceipt
from app.knowledge.errors import KnowledgeWriteConflict
from app.services import commitment_persistence
from app.services.commitment_persistence import load_commitments, persist_commitment
from app.vault.companion_paths import is_companion_path
from app.write_guard import DEFAULT_WRITE_GUARD, WritesBlockedError
from tests.api._review_flow import ITEM_ID, NOTE_UUID, ReviewFlow, make_review_flow


@pytest.fixture()
def flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, product_model_access_gateway: Any
) -> ReviewFlow:
    return make_review_flow(tmp_path, monkeypatch)


def test_approved_note_is_on_the_review_list_and_receipts_agree(flow: ReviewFlow) -> None:
    assert flow.review_list() == []

    confirmed = flow.approve()

    # The response, the list, the note, the inspector and the briefing tell the same story.
    assert confirmed["status"] == "executed"
    assert confirmed["outcome"] == confirmed["receipt"]["outcome"] == "success"
    assert confirmed["downstream_state"] == "not_required"
    assert "panel.governance.requested" not in confirmed["events_emitted"]

    [item] = flow.review_list()
    assert item["commitment_id"] == ITEM_ID
    assert item["kind"] == "review_return"
    assert item["state"] == "open"
    assert item["summary"] == "Solar panels"
    assert item["target_ref"] == "note.md"
    assert item["can_complete"] is True

    assert "> - ✅ Queue for review (" in flow.note_text()

    [receipt] = [
        row
        for row in flow.note_receipts()
        if row["receipt_id"] == confirmed["receipt"]["receipt_id"]
    ]
    assert receipt["status"] == "success"
    assert receipt["state"] == "applied"
    assert receipt["display_verb"] == "Queued for review"

    [briefed] = compose._read_commitments(vault_context=flow.context, vault_root=flow.vault)
    assert briefed.commitment_id == ITEM_ID
    assert briefed.summary == "Solar panels"

    # Queueing for review says nothing about the note's own quality or status.
    assert "review_state" not in flow.note_text()
    assert "maturity" not in flow.note_text()


@pytest.mark.parametrize("decider", ["llm", "rule"])
def test_a_model_cannot_drop_an_approved_note(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch, decider: str
) -> None:
    class ChoosesNothing:
        def select_actions(self, _state: Any) -> tuple[set[str], dict[str, str]]:
            return set(), {}

    monkeypatch.setenv("PANEL_AGENT_DECIDER", decider)
    monkeypatch.setattr(panel_graph, "get_cognition_backend", lambda _mode: ChoosesNothing())

    assert flow.approve()["status"] == "executed"
    assert len(flow.review_list()) == 1


def test_a_model_cannot_drop_a_ticked_note_among_other_actions(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agents.panel_agent.runtime import execute_panel_intent

    class ChoosesNothing:
        def select_actions(self, _state: Any) -> tuple[set[str], dict[str, str]]:
            return set(), {}

    monkeypatch.setattr(panel_graph, "get_cognition_backend", lambda _mode: ChoosesNothing())
    event = _ticked_event("a", trust_verb="APPLY")
    other = event.payload.actions[0].model_copy(
        update={"id": "b", "label": "Other", "checked": False, "mapping": None}
    )
    event.payload.actions.append(other)

    result = execute_panel_intent(event, vault_root=flow.vault)

    assert [(a.id, a.status) for a in result.actions] == [("a", "triggered"), ("b", "skipped")]
    assert len(flow.review_list()) == 1


def test_failed_list_write_is_not_reported_as_executed(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unwritable(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("vault folder is read-only")

    with monkeypatch.context() as fault:
        fault.setattr(commitment_persistence, "write_note_relative", unwritable)
        confirmed = flow.approve()

    assert confirmed["status"] == "logged"
    assert confirmed["outcome"] == confirmed["receipt"]["outcome"] == "logged"
    assert flow.review_list() == []
    assert "✅" not in flow.note_text()
    assert "⚠️ Queue for review (could not be added to the Review list" in flow.note_text()
    [receipt] = [
        row
        for row in flow.note_receipts()
        if row["receipt_id"] == confirmed["receipt"]["receipt_id"]
    ]
    assert receipt["state"] == "failed"

    # The failure does not stand in the way of a new try.
    assert flow.approve()["status"] == "executed"
    assert len(flow.review_list()) == 1


def _refuse_note_write(fault: pytest.MonkeyPatch, error: Exception) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise error

    fault.setattr(panel_runtime, "write_note_from_absolute", refuse)


def test_listed_note_has_a_receipt_when_the_note_changed_meanwhile(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    conflict = WriteReceipt(
        operation="write_note",
        locator=NoteLocator(vault="Vault", path="note.md"),
        adapter="fs_vault",
        outcome="conflict_staged",
        conflict_artifact="note.concurrent-save-test.md",
    )
    before = flow.note_text()
    with monkeypatch.context() as fault:
        _refuse_note_write(fault, KnowledgeWriteConflict("note changed", receipt=conflict))
        confirmed = flow.approve()

    # The status is about the note, and a refused note write is never "executed". The
    # receipt is about the Review list, where the note now is.
    assert (confirmed["status"], confirmed["source_state"]) == ("conflicted", "not_applied")
    assert flow.note_text() == before
    assert len(flow.review_list()) == 1
    assert confirmed["receipt"]["outcome"] == "success"
    assert confirmed["events_emitted"] == ["panel.action.logged"]
    [receipt] = [
        row
        for row in flow.note_receipts()
        if row["receipt_id"] == confirmed["receipt"]["receipt_id"]
    ]
    assert receipt["state"] == "applied"

    assert flow.approve()["status"] == "executed"
    assert len(flow.review_list()) == 1


@pytest.mark.parametrize("receipt_is_saved", [True, False])
def test_uncertain_note_write_is_not_acknowledged_but_the_list_change_is_recorded(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch, receipt_is_saved: bool
) -> None:
    with monkeypatch.context() as fault:
        _refuse_note_write(fault, OSError("disk error"))
        if not receipt_is_saved:
            fault.setattr(panel_runtime, "append_jsonl_outbox_event", lambda *_a, **_k: False)
        response = flow.confirm_response()

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert (detail["state"], detail["source_state"]) == ("not_acknowledged", "unknown")
    assert detail["error"] == (
        "panel_source_reconciliation_required"
        if receipt_is_saved
        else "authority_receipt_persistence_failed"
    )
    assert len(flow.review_list()) == 1
    assert [row["state"] for row in flow.note_receipts()] == ["applied"] * receipt_is_saved


def test_note_is_listed_once_and_can_be_queued_again_after_done(flow: ReviewFlow) -> None:
    assert flow.approve()["status"] == "executed"
    assert flow.approve()["status"] == "executed"
    assert len(flow.review_list()) == 1

    assert flow.done().status_code == 200
    assert flow.review_list() == []

    assert flow.approve()["status"] == "executed"
    [item] = flow.review_list()
    assert item["state"] == "open"
    # When it was last reviewed survives being queued again.
    assert item["last_reviewed_relative"] == "today"


def test_done_takes_the_note_off_the_list_and_leaves_a_receipt(flow: ReviewFlow) -> None:
    flow.approve()

    first = flow.done()

    assert first.status_code == 200, first.text
    body = first.json()
    assert body["commitment_id"] == ITEM_ID
    assert body["state"] == "done"
    assert body["changed"] is True
    assert flow.review_list() == []
    assert compose._read_commitments(vault_context=flow.context, vault_root=flow.vault) == ()

    [event] = [e for e in flow.events("panel.action.logged") if e["event_id"] == body["receipt_id"]]
    assert event["timestamp"]
    assert event["payload"]["transition"] == {
        "commitment_id": ITEM_ID,
        "transition_family": "commitment_state",
        "before_state": "open",
        "after_state": "done",
        "cause": "owner_done",
    }
    [receipt] = [r for r in flow.note_receipts() if r["receipt_id"] == body["receipt_id"]]
    assert receipt["display_verb"] == "Reviewed"

    # A second press changes nothing and writes no second receipt.
    before = len(flow.events("panel.action.logged"))
    again = flow.done()
    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["receipt_id"] is None
    assert len(flow.events("panel.action.logged")) == before


def test_done_is_refused_when_writes_are_blocked_or_kind_is_not_review(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow.approve()

    def blocked(action: str) -> None:
        raise WritesBlockedError(state="safe_mode", reason="maintenance", action=action)

    with monkeypatch.context() as fault:
        fault.setattr(DEFAULT_WRITE_GUARD, "assert_writes_allowed", blocked)
        refused = flow.done()
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "writeguard_blocked"
    assert len(flow.review_list()) == 1

    persist_commitment(
        CommitmentRecord(
            commitment_id="call-the-bank", commitment_kind="next_action", state="next"
        ),
        vault_context=flow.context,
    )
    other = flow.done("call-the-bank")
    assert other.status_code == 409
    assert other.json()["detail"]["error"] == "commitment_not_completable"
    states = {r.commitment_id: r.state for r in load_commitments(vault_context=flow.context)}
    assert states["call-the-bank"] == "next"

    assert flow.done("nothing-here").status_code == 404


def test_done_does_not_write_outside_the_sealed_vault(flow: ReviewFlow, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.routes.companion import complete_companion_commitment

    flow.approve()
    other = tmp_path / "other-vault"
    other.mkdir()
    sealed_elsewhere: Any = SimpleNamespace(state=SimpleNamespace(compatibility_write_root=other))

    with pytest.raises(HTTPException) as refused:
        complete_companion_commitment(ITEM_ID, sealed_elsewhere)

    assert refused.value.status_code == 409
    assert len(flow.review_list()) == 1


def test_done_without_a_saved_receipt_is_not_acknowledged(
    flow: ReviewFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow.approve()
    monkeypatch.setattr(confirmation, "append_jsonl_outbox_event", lambda *_a, **_k: False)

    response = flow.done()

    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "authority_receipt_persistence_failed"
    assert "off the Review list" in response.json()["detail"]["message"]
    assert flow.review_list() == []


def test_note_moved_or_without_identity_still_has_one_item(flow: ReviewFlow) -> None:
    flow.approve()
    (flow.vault / "moved.md").write_text(flow.note_text(), encoding="utf-8")
    (flow.vault / "note.md").unlink()
    flow.approve("moved.md")
    [item] = flow.review_list("moved.md")
    assert item["commitment_id"] == ITEM_ID
    assert item["target_ref"] == "moved.md"

    (flow.vault / "plain.md").write_text("Just text.\n", encoding="utf-8")
    flow.approve("plain.md")
    flow.approve("plain.md")
    assert [i["summary"] for i in flow.review_list("moved.md")].count("plain") == 1


def test_odd_title_and_path_do_not_hide_the_briefing_list(flow: ReviewFlow) -> None:
    # Two spaces in the file name and a line break in the title: each alone would make the
    # briefing drop its whole commitments section.
    (flow.vault / "odd  name.md").write_text(
        '---\ntitle: "First line\\nsecond line"\n---\nBody.\n', encoding="utf-8"
    )

    assert flow.approve("odd  name.md")["status"] == "executed"

    [item] = compose._read_commitments(vault_context=flow.context, vault_root=flow.vault)
    assert item.summary == "First line second line"
    assert item.target_ref is None


def test_list_records_are_not_treated_as_notes(flow: ReviewFlow) -> None:
    flow.approve()

    [record] = list(flow.vault.rglob(f"commitments/{ITEM_ID}.md"))

    # Ingest, the watcher and the index check all leave out what this filter names.
    assert is_companion_path(record, flow.vault)
    assert is_companion_path(record.relative_to(flow.vault), flow.vault)
    assert not is_companion_path(flow.vault / "note.md", flow.vault)


def _ticked_event(action_id: str, *, trust_verb: str) -> PanelIntentEvent:
    return PanelIntentEvent(
        payload=PanelIntentPayload(
            note=NoteRef(uuid=NOTE_UUID, path="note.md"),
            panel=PanelInfo(panel_id="p", instruction=""),
            actions=[
                PanelIntentAction(
                    id=action_id,
                    label="Queue for review",
                    checked=True,
                    mapping=PanelActionMapping(
                        id="queue_review",
                        intent_type="note_lifecycle",
                        downstream_event="panel.governance.requested",
                        trust_verb=trust_verb,
                    ),
                )
            ],
        )
    )


def test_queue_review_needs_an_explicit_apply(flow: ReviewFlow) -> None:
    from app.agents.panel_agent.runtime import execute_panel_intent

    result = execute_panel_intent(
        _ticked_event("suggested", trust_verb="SUGGEST"), vault_root=flow.vault
    )

    assert [a.status for a in result.actions] == ["logged"]
    assert result.actions[0].details["reason"] == "admission_required"
    assert flow.review_list() == []
