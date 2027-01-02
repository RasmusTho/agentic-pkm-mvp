from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.routes import ask as ask_module
from app.retrieval.hybrid import get_store
from app.settings.models import LLMRoutingSettings, SettingsBundle


def _stub_embeddings(monkeypatch) -> None:
    monkeypatch.setattr("app.index.embeddings.embed_texts", lambda texts, **_kwargs: [[0.1, 0.1, 0.1] for _ in texts])
    monkeypatch.setattr("app.index.embeddings.embed_text", lambda text, **_kwargs: [0.1, 0.1, 0.1])
    monkeypatch.setattr("app.retrieval.hybrid.embed_text", lambda text, language=None: [0.1, 0.1, 0.1])

    def _fake_embed_batches(gen):
        docs = list(gen)
        yield [[0.1, 0.1, 0.1] for _ in docs]

    monkeypatch.setattr("app.retrieval.hybrid.embed_batches", _fake_embed_batches)


def test_ask_uses_llm_when_enabled(monkeypatch, mock_product_api_routes) -> None:
    _stub_embeddings(monkeypatch)
    monkeypatch.setenv("REASONING_ENABLE", "1")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("REASONING_PROVIDER", "mock")
    hybrid = get_store()
    hybrid.set_documents(
        [
            {
                "doc_id": "vault-llm",
                "text": "Vault note about llm composed answers and hot bias.",
                "source_ref": "vault/path",
                "payload": {"origin": "vault", "zone": "hot", "title": "Vault LLM"},
            },
            {
                "doc_id": "external-llm",
                "text": "External document also about llm composed answers.",
                "source_ref": "external/path",
                "payload": {"origin": "external_article", "title": "External LLM"},
            },
        ]
    )
    ask_module._HYBRID_WARMED = True
    client = TestClient(app)
    try:
        resp = client.post("/api/ask", json={"question": "llm composed answers"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["sources"], "Expected sources from hybrid store"
        assert "MOCK_ASK_ANSWER" in data["answer"]
        assert len(data["sources"]) <= 10
    finally:
        hybrid.set_documents([])
        ask_module._HYBRID_WARMED = False
        os.environ.pop("REASONING_ENABLE", None)
        os.environ.pop("LLM_PROVIDER", None)
        os.environ.pop("REASONING_PROVIDER", None)


def _block_synthesis_gate(monkeypatch) -> None:
    """Force the Expansion Activation Gate (#2026) to block ASK synthesis.

    Post-#2026 the gate, not ``REASONING_ENABLE``, decides whether synthesis
    runs; the literal-snippet fallback is reached when the gate blocks.
    """
    from datetime import datetime, timezone

    from app.activation.ask_synthesis import ASK_SYNTHESIS_CAPABILITY_ID
    from app.activation.gate import (
        ActivationDecision,
        ConsumingAuthority,
        GateDecisionReceipt,
    )

    def _blocked(source_ids, **kwargs):  # type: ignore[no-untyped-def]
        return ActivationDecision(
            capability_id=ASK_SYNTHESIS_CAPABILITY_ID,
            activatable=False,
            blocked_reasons=["admissibility_undeclared"],
            admitted_artifact_ids=[],
            receipt=GateDecisionReceipt(
                receipt_id="blocked",
                capability_id=ASK_SYNTHESIS_CAPABILITY_ID,
                consuming_authority=ConsumingAuthority.READ_ONLY,
                outcome="blocked",
                blocked_reasons=["admissibility_undeclared"],
                evaluated=[],
                admitted_artifact_ids=[],
                created_at=datetime.now(tz=timezone.utc),
            ),
        )

    monkeypatch.setattr("app.agents.ask.graph.evaluate_ask_synthesis", _blocked)


def test_ask_falls_back_when_synthesis_gate_blocks(monkeypatch, mock_product_api_routes) -> None:
    _stub_embeddings(monkeypatch)
    os.environ.pop("REASONING_ENABLE", None)
    _block_synthesis_gate(monkeypatch)
    hybrid = get_store()
    hybrid.set_documents(
        [
            {
                "doc_id": "vault-fallback",
                "text": "Vault fallback snippet should be used when llm is off.",
                "source_ref": "vault/path",
                "payload": {"origin": "vault", "zone": "hot", "title": "Vault Fallback"},
            },
            {
                "doc_id": "external-fallback",
                "text": "External doc should not override vault when llm is off.",
                "source_ref": "external/path",
                "payload": {"origin": "external_article", "title": "External Fallback"},
            },
        ]
    )
    ask_module._HYBRID_WARMED = True
    client = TestClient(app)
    try:
        resp = client.post("/api/ask", json={"question": "fallback snippet"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["sources"], "Expected sources from hybrid store"
        assert "mock_ask_answer" not in data["answer"].lower()
        assert "vault fallback snippet" in data["answer"].lower()
    finally:
        hybrid.set_documents([])
        ask_module._HYBRID_WARMED = False


def test_ask_no_hits_returns_empty_sources(monkeypatch) -> None:
    _stub_embeddings(monkeypatch)
    hybrid = get_store()
    hybrid.set_documents([])
    ask_module._HYBRID_WARMED = True
    client = TestClient(app)
    try:
        resp = client.post("/api/ask", json={"question": "no hits expected"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["answer"] == "No results found."
        assert data["sources"] == []
    finally:
        ask_module._HYBRID_WARMED = False


def _ask_with_routing(monkeypatch, *, channel: str, routing: LLMRoutingSettings):
    _stub_embeddings(monkeypatch)
    monkeypatch.setenv("PKM_ENVIRONMENT", channel)
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("LLM_PROVIDER_ENFORCE", "0")
    for name in ("LLM_FORCE_PROVIDER", "LLM_FORCE_MODEL", "REASONING_PROVIDER", "REASONING_MODEL", "CI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.config.llm._ACTIVE_PROVIDER", None)
    monkeypatch.setattr(
        "app.components.llm.router.get_settings_bundle", lambda: SettingsBundle(llm_routing=routing)
    )
    hybrid = get_store()
    hybrid.set_documents(
        [
            {
                "doc_id": "vault-heron",
                "text": "The purple heron nests beside the lagoon.",
                "source_ref": "vault/heron",
                "payload": {"origin": "vault", "zone": "hot", "title": "Heron"},
            }
        ]
    )
    monkeypatch.setattr(ask_module, "_HYBRID_WARMED", True)
    try:
        return TestClient(app).post("/api/ask", json={"question": "purple heron"})
    finally:
        hybrid.set_documents([])


def _assert_model_refusal(response) -> None:
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["error"] == "ask_model_not_configured"
    assert detail["trace_id"]
    assert "MOCK" not in response.text


def test_prod_ask_without_a_model_fails_visibly(monkeypatch) -> None:
    _assert_model_refusal(_ask_with_routing(monkeypatch, channel="prod", routing=LLMRoutingSettings()))


def test_prod_ask_with_only_task_rules_fails_visibly(monkeypatch) -> None:
    routing = LLMRoutingSettings.model_validate(
        {"tasks": {"extract.synthesis": {"primary": {"provider": "openai", "model": "gpt-6-luna"}}}}
    )
    _assert_model_refusal(_ask_with_routing(monkeypatch, channel="prod", routing=routing))


@pytest.mark.parametrize("channel", ["dev", "test"])
def test_mock_ask_is_allowed_outside_prod(monkeypatch, channel: str) -> None:
    response = _ask_with_routing(monkeypatch, channel=channel, routing=LLMRoutingSettings())
    assert response.status_code == 200
    assert "MOCK_ASK_ANSWER" in response.json()["answer"]
