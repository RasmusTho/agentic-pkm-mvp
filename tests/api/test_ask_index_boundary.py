from __future__ import annotations

from fastapi.testclient import TestClient

from app.agents.ask.state import AgentState
from app.api.app import app
from app.api.routes import ask as ask_module
from app.retrieval.capability import RetrievalIndexReadiness


def test_ask_uses_retrieval_readiness(monkeypatch) -> None:
    """ASK warms through Retrieval, even when no local store ``all()`` exists."""

    import app.retrieval.hybrid as hybrid

    calls: list[str] = []

    def fake_warm():  # type: ignore[no-untyped-def]
        calls.append("warm")
        return RetrievalIndexReadiness("empty")

    class NoAllBackend:
        def all(self):  # pragma: no cover - reaching this is the failure under test
            raise AssertionError("ASK reached the local hybrid store")

    monkeypatch.setattr(ask_module, "warm_retrieval_cache", fake_warm)
    monkeypatch.setattr(hybrid, "get_store", lambda: NoAllBackend())
    monkeypatch.setattr(
        ask_module,
        "run_ask_graph",
        lambda query, **kwargs: AgentState(query=query, answer="No results found.", hits=[]),
    )
    ask_module._HYBRID_WARMED = False

    try:
        response = TestClient(app).post("/api/ask", json={"question": "empty index"})
        assert response.status_code == 200
        assert calls == ["warm"]
        assert response.json()["sources"] == []
    finally:
        ask_module._HYBRID_WARMED = False


def test_ask_reports_retrieval_unavailable(monkeypatch) -> None:
    """A warm-up outage is not allowed to masquerade as an empty successful answer."""

    monkeypatch.setattr("app.api.app._warm_retrieval_cache", lambda: None)
    monkeypatch.setattr(
        ask_module,
        "warm_retrieval_cache",
        lambda: RetrievalIndexReadiness("unavailable", reason="index owner unavailable"),
    )
    monkeypatch.setattr(
        ask_module,
        "run_ask_graph",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("ASK graph ran while unavailable")),
    )
    ask_module._HYBRID_WARMED = False

    response = TestClient(app).post("/api/ask", json={"question": "backend outage"})

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "index_unavailable"
