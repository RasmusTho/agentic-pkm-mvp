"""Compose the outbox worker's feature operations at the process boundary."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from app.workers.outbox_worker import WorkerHandlers


def production_outbox_handlers() -> WorkerHandlers:
    from app.agents.panel_agent.execution import refresh_panel_note_object, run_panel_note_execution
    from app.eval.failure_capture import draft_dead_letter_case, is_schema_violation_reason
    from app.indexer.consumer import process_event as process_indexer_event
    from app.episode_debrief.synthesis import DebriefSynthesisError, synthesize_debrief
    from app.promotion.consumer import consume_promotion_intent_payload
    from app.workers.outbox_worker import WorkerHandlers

    def debrief(payload: Mapping[str, Any], *, vault_root: Path | None, vault_binding_id: str) -> None:
        if vault_root is None:
            raise DebriefSynthesisError("debrief requires a selected vault")
        report = synthesize_debrief(payload, vault_root=vault_root, vault_binding_id=vault_binding_id)
        if report["status"] == "blocked":
            raise DebriefSynthesisError("debrief activation blocked: " + ", ".join(report["reasons"]))

    return WorkerHandlers(
        refresh_panel=refresh_panel_note_object,
        execute_panel=run_panel_note_execution,
        consume_promotion=consume_promotion_intent_payload,
        synthesize_debrief=debrief,
        process_indexer_event=process_indexer_event,
        draft_dead_letter_case=draft_dead_letter_case,
        is_schema_violation_reason=is_schema_violation_reason,
    )


def _run_worker() -> None:
    from app.workers.outbox_worker import run

    run(handlers=production_outbox_handlers())


def main() -> None:
    from app.cli import process_restart

    if not process_restart.enabled():
        _run_worker()
        return
    from app.observability.logging_setup import configure_json_logging

    configure_json_logging()
    process_restart.run_with_restart("worker", _run_worker)


if __name__ == "__main__":
    main()
