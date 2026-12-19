from fastapi.testclient import TestClient

from app.api.app import app
from app.retrieval.capability import RetrievalIndexReadiness
from app.retrieval.hybrid import get_store


def _keep_synthetic_cache(monkeypatch) -> None:
    """Keep direct cache fixtures intact while exercising the ASK consumer."""

    monkeypatch.setattr("app.api.app._warm_retrieval_cache", lambda: None)
    monkeypatch.setattr(
        "app.api.routes.ask.warm_retrieval_cache",
        lambda: RetrievalIndexReadiness("ready", indexed_documents_for_context=2, indexed_documents_total=2),
    )
    monkeypatch.setattr("app.api.routes.ask._HYBRID_WARMED", False)


def test_ask_endpoint_returns_sources(monkeypatch, mock_product_api_routes):
    # This fixture seeds the cache-through with a synthetic corpus. Keep startup
    # and route warm-up on the new Retrieval-owned boundary so the fixture is not
    # replaced by an empty durable index before the request runs.
    _keep_synthetic_cache(monkeypatch)
    monkeypatch.setattr("app.index.embeddings.embed_texts", lambda texts, **_kwargs: [[0.1, 0.1, 0.1] for _ in texts])
    monkeypatch.setattr("app.index.embeddings.embed_text", lambda text, **_kwargs: [0.1, 0.1, 0.1])
    monkeypatch.setattr("app.retrieval.hybrid.embed_text", lambda text, language=None: [0.1, 0.1, 0.1])

    def _fake_embed_batches(gen):
        docs = list(gen)
        yield [[0.1, 0.1, 0.1] for _ in docs]

    monkeypatch.setattr("app.retrieval.hybrid.embed_batches", _fake_embed_batches)
    store = get_store()
    store.set_documents(
        [
            {"doc_id": "a1", "text": "This is a vault note about testing.", "source_ref": "vault/path"},
            {"doc_id": "b2", "text": "External reference document.", "source_ref": "external/path"},
        ]
    )
    client = TestClient(app)
    resp = client.post("/api/ask", json={"question": "testing"})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("answer")
    assert isinstance(body.get("sources"), list)
    assert body["sources"]
    first = body["sources"][0]
    assert "uuid" in first


def test_ask_payload_without_zone_does_not_fail(monkeypatch, mock_product_api_routes):
    """Regression test: normal ingested artifacts without payload zone should not produce misleading behavior."""
    _keep_synthetic_cache(monkeypatch)
    monkeypatch.setattr("app.index.embeddings.embed_texts", lambda texts, **_kwargs: [[0.1, 0.1, 0.1] for _ in texts])
    monkeypatch.setattr("app.index.embeddings.embed_text", lambda text, **_kwargs: [0.1, 0.1, 0.1])
    monkeypatch.setattr("app.retrieval.hybrid.embed_text", lambda text, language=None: [0.1, 0.1, 0.1])

    def _fake_embed_batches(gen):
        docs = list(gen)
        yield [[0.1, 0.1, 0.1] for _ in docs]

    monkeypatch.setattr("app.retrieval.hybrid.embed_batches", _fake_embed_batches)
    store = get_store()
    # Payloads without zone field (normal ingested artifacts)
    store.set_documents(
        [
            {
                "doc_id": "normal-1",
                "text": "Normal vault note without zone payload.",
                "source_ref": "vault/normal",
                "payload": {"origin": "vault", "title": "Normal Note", "trust": "own_raw"},
            },
            {
                "doc_id": "normal-2",
                "text": "Another normal note without zone.",
                "source_ref": "vault/another",
                "payload": {"origin": "vault", "title": "Another Note"},
            },
        ]
    )
    client = TestClient(app)
    resp = client.post("/api/ask", json={"question": "normal vault note"})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("answer")
    assert isinstance(body.get("sources"), list)
    assert body["sources"]
    # Verify zone is not returned from payloads without zone field
    for source in body["sources"]:
        assert source.get("zone") is None, "Zone should not be derived from payload for normal artifacts"
