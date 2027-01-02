# Reasoning multi-note entrypoint:
#   app/reasoning/multi.py:run_multi_note_reasoning(...)
from __future__ import annotations

import os

import pytest

from app.reasoning.multi import run_multi_note_reasoning
from app.reasoning.schema import Claim, Evidence, Inference, ReasoningOutput
from app.reasoning.store import reset_reasoning_store
from app.stores import get_object_store
from tests.helpers.providers import mock_reasoning_env as mock_reasoning_env
from tests.helpers.pkm_alpha_helper import load_pkm_alpha_subset_for_reasoning, reset_memory_stores

pytestmark = [pytest.mark.not_pg, pytest.mark.alpha_llm]


@pytest.fixture
def memory_object_store(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("REASONING_ENABLE", "1")
    reset_memory_stores()
    yield get_object_store()
    reset_reasoning_store()
    reset_memory_stores()


def _reasoning_item_mentions_both_sources(item, ids: set[str]) -> bool:
    text_fields = []
    for attr in ("rationale", "text", "reason"):
        val = getattr(item, attr, None)
        if isinstance(val, str):
            text_fields.append(val)
    combined = " ".join(text_fields)
    return all(str(source_id) in combined for source_id in ids)


@pytest.mark.usefixtures("mock_reasoning_env")
def test_reasoning_multi_note_synthesizes_across_pkm_alpha(memory_object_store) -> None:
    assert os.environ["REASONING_PROVIDER"] == "mock"
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    concept_id = ids["concept"]
    project_id = ids["project"]

    result = run_multi_note_reasoning([concept_id, project_id])

    assert result is not None
    assert result.inferences or result.claims
    assert any(
        _reasoning_item_mentions_both_sources(item, {concept_id, project_id})
        for item in (result.inferences or result.claims or [])
    )


def test_multi_note_provider_failure_is_degraded_without_synthetic_claims(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    object_ids = [ids["concept"], ids["project"]]

    monkeypatch.setattr(
        "app.reasoning.multi.run_reasoning_claims_for_object",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("provider unavailable")),
    )

    failed = run_multi_note_reasoning(object_ids)

    assert failed.outcome == "provider_failure"
    assert failed.degraded is True
    assert failed.degraded_reason == "provider_failure"
    assert failed.claims == []
    assert failed.evidence == []
    assert failed.inferences == []

    monkeypatch.setattr(
        "app.reasoning.multi.run_reasoning_claims_for_object",
        lambda *_args, **_kwargs: ReasoningOutput(),
    )

    empty = run_multi_note_reasoning(object_ids)

    assert empty.outcome == "empty_output"
    assert empty.degraded is True
    assert empty.degraded_reason == "empty_provider_output"
    assert empty.claims == []
    assert empty.evidence == []
    assert empty.inferences == []

    missing = run_multi_note_reasoning(["not-a-stored-object"])

    assert missing.outcome == "missing_input"
    assert missing.degraded is True
    assert missing.degraded_reason == "missing_input"
    assert missing.claims == []
    assert missing.evidence == []
    assert missing.inferences == []

    empty_request = run_multi_note_reasoning([])

    assert empty_request.outcome == "missing_input"
    assert empty_request.degraded is True
    assert empty_request.degraded_reason == "missing_input"
    assert empty_request.claims == []
    assert empty_request.evidence == []
    assert empty_request.inferences == []


def test_multi_note_success_preserves_real_provider_output(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    object_ids = [ids["concept"], ids["project"]]

    def provider_result(object_id: str, *, trace_id: str | None = None) -> ReasoningOutput:
        del trace_id
        suffix = "concept" if object_id == ids["concept"] else "project"
        claim_id = f"claim-{suffix}"
        return ReasoningOutput(
            claims=[
                Claim(
                    id=claim_id,
                    object_uuid=object_id,
                    text=f"Real provider claim for {suffix}",
                    modality="assertion",
                    confidence=0.9,
                )
            ],
            evidence=[
                Evidence(
                    id=f"evidence-{suffix}",
                    object_uuid=object_id,
                    source_ref=f"{suffix}.md",
                    kind="document",
                    strength=0.8,
                )
            ],
            inferences=[
                Inference(
                    id=f"inference-{suffix}",
                    premises=[claim_id],
                    conclusion_id=claim_id,
                    type="support",
                    rationale=f"Provider rationale for {suffix}",
                )
            ],
        )

    monkeypatch.setattr("app.reasoning.multi.run_reasoning_claims_for_object", provider_result)

    result = run_multi_note_reasoning(object_ids)

    assert result.outcome == "success"
    assert result.degraded is False
    assert result.degraded_reason is None
    assert {claim.id for claim in result.claims} == {"claim-concept", "claim-project"}
    assert {evidence.id for evidence in result.evidence} == {
        "evidence-concept",
        "evidence-project",
    }
    assert {"inference-concept", "inference-project"}.issubset(
        {inference.id for inference in result.inferences}
    )


def test_multi_note_missing_input_preserves_only_real_provider_cognition(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    available_ids = [ids["concept"], ids["project"]]

    def provider_result(object_id: str, *, trace_id: str | None = None) -> ReasoningOutput:
        del trace_id
        return ReasoningOutput(
            claims=[
                Claim(
                    id=f"claim-{object_id}",
                    object_uuid=object_id,
                    text=f"Provider claim for {object_id}",
                    modality="assertion",
                    confidence=0.9,
                )
            ]
        )

    monkeypatch.setattr("app.reasoning.multi.run_reasoning_claims_for_object", provider_result)

    result = run_multi_note_reasoning(
        [available_ids[0], "not-a-stored-object", available_ids[1]]
    )

    assert result.outcome == "missing_input"
    assert result.degraded is True
    assert {claim.id for claim in result.claims} == {
        f"claim-{available_ids[0]}",
        f"claim-{available_ids[1]}",
    }
    assert result.inferences == []


def test_multi_note_attributes_each_claim_to_the_source_that_was_read(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real model is not told the source UUID and numbers every answer from c1."""
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    object_ids = [ids["concept"], ids["project"]]

    def provider_result(object_id: str, *, trace_id: str | None = None) -> ReasoningOutput:
        del trace_id
        return ReasoningOutput(
            claims=[
                Claim(id=claim_id, object_uuid="unknown", text=f"{claim_id} of {object_id}",
                      modality="assertion", confidence=0.9)
                for claim_id in ("c1", "c2")
            ],
            evidence=[
                Evidence(id="e1", object_uuid="unknown", source_ref="note",
                         kind="document", strength=0.8)
            ],
            inferences=[
                Inference(id="i1", premises=["c1"], conclusion_id="c2", type="support",
                          rationale=f"Why in {object_id}")
            ],
        )

    monkeypatch.setattr("app.reasoning.multi.run_reasoning_claims_for_object", provider_result)

    result = run_multi_note_reasoning(object_ids)

    claims = {claim.id: claim for claim in result.claims}
    assert len(claims) == 4
    assert all(claim.text.endswith(claim.object_uuid) for claim in result.claims)
    assert {item.object_uuid for item in result.evidence} == set(object_ids)
    assert len({item.id for item in result.evidence}) == 2
    synthesis = next(item for item in result.inferences if item.type == "synthesis")
    assert [claims[premise].object_uuid for premise in synthesis.premises] == object_ids
    own = [item for item in result.inferences if item.type == "support"]
    assert len({item.id for item in own}) == 2
    for inference in own:
        linked = [*inference.premises, inference.conclusion_id]
        source = {claims[claim_id].object_uuid for claim_id in linked}
        assert len(source) == 1
        assert inference.rationale == f"Why in {source.pop()}"


def test_multi_note_leaves_empty_claim_ids_for_the_caller_to_refuse(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    monkeypatch.setattr(
        "app.reasoning.multi.run_reasoning_claims_for_object",
        lambda _object_id, **_kwargs: ReasoningOutput(
            claims=[Claim(id=" ", object_uuid="unknown", text="t", modality="assertion", confidence=0.5)]
        ),
    )

    result = run_multi_note_reasoning([ids["concept"], ids["project"]])

    assert [claim.id for claim in result.claims] == [" ", " "]


def test_multi_note_source_without_claims_does_not_degrade_the_others(
    memory_object_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = load_pkm_alpha_subset_for_reasoning(memory_object_store)
    silent, speaking = ids["concept"], ids["project"]
    answers = {
        silent: ReasoningOutput(),
        speaking: ReasoningOutput(
            claims=[
                Claim(id=claim_id, object_uuid="unknown", text=claim_id, modality="assertion", confidence=0.9)
                for claim_id in ("c1", "c2")
            ]
        ),
    }
    monkeypatch.setattr(
        "app.reasoning.multi.run_reasoning_claims_for_object",
        lambda object_id, **_kwargs: answers[object_id],
    )

    result = run_multi_note_reasoning([silent, speaking])

    assert result.outcome == "success"
    assert result.degraded is False
    assert {claim.object_uuid for claim in result.claims} == {speaking}
    # Nothing came from the silent source, so nothing may claim a synthesis with it.
    assert result.inferences == []

    answers[silent] = ReasoningOutput(
        outcome="provider_failure", degraded_reason="provider_failure"
    )
    failed = run_multi_note_reasoning([silent, speaking])

    assert failed.outcome == "provider_failure"
    assert failed.degraded is True
