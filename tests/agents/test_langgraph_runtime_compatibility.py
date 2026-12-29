"""The compiled ASK and PanelAgent graphs keep their results across LangGraph versions (#7018).

Both entrypoints fall back to a default state when the graph result cannot be read. The tests
assert values that only the graph nodes can produce, so such a fallback fails them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents.ask import graph as ask_graph
from app.agents.ask.state import AgentState
from app.agents.panel_agent import graph as panel_graph
from app.agents.panel_agent.state import PanelAgentState
from app.components.concurrency import IdempotencyGuard
from app.components.settings.panel_actions_loader import PanelActionCatalog, PanelActionDescriptor
from app.events.panel import (
    NoteRef,
    PanelInfo,
    PanelIntentAction,
    PanelIntentEvent,
    PanelIntentPayload,
)
from app.retrieval.capability import RetrievalHit, RetrievalResponse

ACTION_ID = "promote.evergreen"


@pytest.fixture()
def ask_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Replace retrieval, recall and inference. The compiled graph and its nodes stay real."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASK_SYNTHESIS_RECEIPTS_PATH", str(tmp_path / "ask.jsonl"))
    monkeypatch.setenv("RECALL_RECEIPTS_PATH", str(tmp_path / "recall.jsonl"))
    inputs: dict[str, Any] = {"hits": [], "requests": [], "contexts": []}

    def retrieve(request: Any) -> RetrievalResponse:
        inputs["requests"].append(request)
        return RetrievalResponse(
            query=request.query, trace_id=request.trace_id, hits=list(inputs["hits"])
        )

    def answer(_question: str, context: Any, _settings: Any) -> tuple[str, dict[str, Any]]:
        inputs["contexts"].append(context)
        return "Synthetic answer.", {"provider": "synthetic"}

    monkeypatch.setattr(
        ask_graph,
        "compatibility_recall_sources",
        lambda _scope: (ask_graph.RecallSource(root=None, vault_id=None),),
    )
    monkeypatch.setattr(ask_graph, "retrieve", retrieve)
    monkeypatch.setattr(ask_graph, "retrieve_relevant_promoted", lambda *_a, **_k: [])
    monkeypatch.setattr(ask_graph, "retrieve_relevant_provisional", lambda *_a, **_k: None)
    monkeypatch.setattr(ask_graph, "llm_answer", answer)
    return inputs


def test_ask_graph_preserves_scoped_hits_answer_and_trace(ask_inputs: dict[str, Any]) -> None:
    ask_inputs["hits"] = [
        RetrievalHit(
            object_id=f"synthetic-{index}",
            doc_id=f"synthetic-{index}",
            text=f"synthetic body {index}",
            score=0.9 - index / 10,
            snippet=f"synthetic body {index}",
            source_ref=f"vault/synthetic-{index}.md",
            payload={"title": f"Synthetic {index}", "origin": "vault"},
        )
        for index in range(2)
    ]

    result = ask_graph.run_ask_graph(
        "what does the source say?", trace_id="trace-ask", active_scope="scope-a"
    )

    assert isinstance(result, AgentState)
    assert (result.trace_id, result.active_scope) == ("trace-ask", "scope-a")
    (request,) = ask_inputs["requests"]
    assert (request.trace_id, request.scope) == ("trace-ask", "scope-a")
    assert {hit.object_id for hit in result.hits} == {"synthetic-0", "synthetic-1"}
    assert {hit.path for hit in result.hits} == {"vault/synthetic-0.md", "vault/synthetic-1.md"}
    assert result.answer == "Synthetic answer."
    assert result.llm_route == {"provider": "synthetic"}
    assert set(result.synthesis_source_ids) == {"synthetic-0", "synthetic-1"}
    assert result.synthesis_receipt_id
    assert len(ask_inputs["contexts"]) == 1

    # No hits: the graph answers without evidence and never asks for inference.
    ask_inputs["hits"] = []
    empty = ask_graph.run_ask_graph("nothing here?", trace_id="trace-empty", active_scope="scope-a")
    assert (empty.trace_id, empty.active_scope) == ("trace-empty", "scope-a")
    assert empty.hits == [] and empty.synthesis_source_ids == []
    assert empty.answer == "No results found."
    assert empty.synthesis_receipt_id is None
    assert len(ask_inputs["contexts"]) == 1


class _Selection:
    """A cognition backend that always selects the governed action."""

    def select_actions(self, _state: PanelAgentState) -> tuple[set[str], dict[str, str]]:
        return {ACTION_ID}, {ACTION_ID: "synthetic selection"}


def _panel_state(
    trace_id: str, *, checked: bool | None, executed: tuple[str, ...] = ()
) -> PanelAgentState:
    catalog = PanelActionCatalog.from_descriptors(
        [
            PanelActionDescriptor(
                id=ACTION_ID,
                intent_type="promotion",
                trust_verb="APPLY",
                downstream_event="review.promote.evergreen",
                labels=["Make this note evergreen"],
                params={"maturity": "evergreen"},
            )
        ]
    )
    descriptor = catalog.get(ACTION_ID)
    assert descriptor is not None
    actions = (
        []
        if checked is None
        else [
            PanelIntentAction(
                id=ACTION_ID,
                label="Make this note evergreen",
                checked=checked,
                mapping=descriptor.to_mapping(),
            )
        ]
    )
    note = NoteRef(
        uuid="panel-compat-00000000-0000-4000-8000-000000000001", path="vault/Note.md", origin="vault"
    )
    panel = PanelInfo(panel_id="panel-compat", instruction="Make this evergreen.", raw_block=None)
    intent = PanelIntentEvent(
        payload=PanelIntentPayload(note=note, panel=panel, actions=actions), trace_id=trace_id
    )
    return PanelAgentState(
        trace_id=trace_id,
        note=note,
        panel=panel,
        actions=actions,
        intent_event=intent,
        action_catalog=catalog,
        executed_action_ids=list(executed),
    )


def _assert_linked(result: PanelAgentState, trace_id: str) -> list[str]:
    """Every event and the log entry carry the run's trace. Returns the event names in order."""
    assert result.trace_id == trace_id
    assert result.emitted_events
    assert {event.trace_id for event in result.emitted_events} == {trace_id}
    names = [event.event for event in result.emitted_events]
    assert names[0] == "panel.intent.executed" and names[-1] == "panel.log.created"
    assert result.log_entry is not None
    assert result.log_entry.trace_id == trace_id
    assert result.emitted_events[-1].payload == result.log_entry
    assert result.log_entry.actions == result.action_results
    return names


def test_panel_graph_preserves_proposal_replay_and_event_linkage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(panel_graph, "get_default_action_wiring", lambda: {})

    def fresh_guard() -> None:
        monkeypatch.setattr(
            panel_graph, "_IDEMPOTENCY_GUARD", IdempotencyGuard(ttl_seconds=86400.0)
        )

    effects = {"promote.intent.created", "panel.action.triggered"}

    # A fresh proposal is offered, not executed.
    fresh_guard()
    proposed = panel_graph.run_panel_graph(
        _panel_state("trace-proposal", checked=None), cognition_backend=_Selection()
    )
    names = _assert_linked(proposed, "trace-proposal")
    assert not effects & set(names)
    assert proposed.proposed_action_ids == [ACTION_ID]
    assert proposed.executed_action_ids == []
    assert [action.checked for action in proposed.actions] == [False]
    (outcome,) = proposed.action_results
    assert (outcome.id, outcome.status) == (ACTION_ID, "skipped")
    assert outcome.details["reason"] == "proposal_offered"

    # The same action, confirmed by the human, executes once.
    confirmed = panel_graph.run_panel_graph(
        _panel_state("trace-confirmed", checked=True), decider_mode="rule"
    )
    names = _assert_linked(confirmed, "trace-confirmed")
    assert [names.count(effect) for effect in sorted(effects)] == [1, 1]
    assert confirmed.executed_action_ids == [ACTION_ID]
    assert [(r.id, r.status) for r in confirmed.action_results] == [(ACTION_ID, "triggered")]

    # A replay that carries the handled ID adds no effect. A new guard proves that the ID in the
    # graph state is enough, without the process-local memory of the first run.
    fresh_guard()
    replayed = panel_graph.run_panel_graph(
        _panel_state("trace-replay", checked=True, executed=(ACTION_ID,)), decider_mode="rule"
    )
    names = _assert_linked(replayed, "trace-replay")
    assert names == ["panel.intent.executed", "panel.log.created"]
    assert replayed.executed_action_ids == [ACTION_ID]
    assert replayed.action_results == []
