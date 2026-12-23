"""Production exact-source lookup through the composition-bound reader seam."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from app.episode_debrief import store as debrief_store
from app.heimdal.publish import publish_full_observation
from app.retrieval import hybrid
from app.retrieval.capability import RetrievalRequest, retrieve
from app.retrieval.evidence_reader import EvidenceRecord
from tests.heimdal.test_publish import _build_payload


class _BoundReader:
    def __init__(self, *, ref: str, record: EvidenceRecord | None) -> None:
        self.ref = ref
        self.record = record

    def owns(self, artifact_id: str) -> bool:
        return artifact_id == self.ref

    def read(self, artifact_ids: tuple[str, ...]) -> tuple[EvidenceRecord, ...]:
        return (self.record,) if self.record is not None and self.ref in artifact_ids else ()


def _published_row(*, scope: str = "work", content: str = "published observation"):
    payload = _build_payload(observation_id=f"obs-{uuid4()}", content=content)
    payload["scope_hint"] = scope
    return publish_full_observation(
        topic="heimdal.observation.published", payload=payload, source="test.bound-reader"
    )


def _reader_for(monkeypatch, row, *, episode_id: str, binding_id: str = "binding-a"):
    assert row is not None
    ref = f"heimdal.observations:{row.envelope['payload']['observation_id']}"

    def bound_rows(refs, *, scope, episode_id: str, binding_ids):
        if episode_id != "episode-a" or binding_id not in binding_ids or ref not in refs:
            return []
        return [(ref, binding_id, row.envelope)]

    monkeypatch.setattr(debrief_store, "bound_heimdal_observations", bound_rows)
    reader = debrief_store.bound_evidence_reader(
        episode_id=episode_id, scope="work", binding_ids=(binding_id,)
    )
    return ref, reader


def test_bound_evidence_reader_contract(monkeypatch) -> None:
    """Exact lookup admits only the composition-bound, source-validated record."""
    monkeypatch.setattr(hybrid, "_STORE", hybrid.MemoryHybridStore())
    monkeypatch.setattr(hybrid, "_revalidate_cache_generation", lambda: None)
    row = _published_row()
    ref, reader = _reader_for(monkeypatch, row, episode_id="episode-a")
    hybrid._STORE.add_document(
        doc_id="indexed-projection",
        text="indexed projection",
        source_ref="indexed-source",
        payload={
            "domain": "work",
            "vault_binding_id": "binding-a",
            "provenance_ref": ref,
        },
    )

    valid = retrieve(RetrievalRequest(
        query="episode-a", scope="work", artifact_ids=(ref,),
        artifact_binding_ids=("binding-a",), evidence_reader=reader,
    ))
    assert [hit.object_id for hit in valid.hits] == [ref]
    assert valid.hits[0].text == "published observation"

    # A missing membership is an empty exact lookup, never a ranked/indexed substitute.
    _, wrong_episode_reader = _reader_for(monkeypatch, row, episode_id="episode-b")
    missing = retrieve(RetrievalRequest(
        query="episode-b", scope="work", artifact_ids=(ref,),
        artifact_binding_ids=("binding-a",), evidence_reader=wrong_episode_reader,
    ))
    assert missing.hits == []

    # A reader result from a binding outside the composition is refused.
    foreign = EvidenceRecord(
        artifact_ref=ref, object_id=ref, text="foreign", scope="work", binding_id="binding-foreign",
    )
    with pytest.raises(ValueError, match="foreign binding"):
        retrieve(RetrievalRequest(
            query="episode-a", scope="work", artifact_ids=(ref,),
            artifact_binding_ids=("binding-a",), evidence_reader=_BoundReader(ref=ref, record=foreign),
        ))

    # Raw representation validation remains behind the source reader.
    corrupted = deepcopy(row.envelope)
    corrupted["payload"]["content"] = "tampered observation"
    monkeypatch.setattr(
        debrief_store,
        "bound_heimdal_observations",
        lambda refs, **kwargs: [(ref, "binding-a", corrupted)],
    )
    with pytest.raises(ValueError, match="content hash"):
        retrieve(RetrievalRequest(
            query="episode-a", scope="work", artifact_ids=(ref,),
            artifact_binding_ids=("binding-a",), evidence_reader=debrief_store.bound_evidence_reader(
                episode_id="episode-a", scope="work", binding_ids=("binding-a",)
            ),
        ))


def test_exact_source_reader_survives_foreign_only_index_readiness(monkeypatch) -> None:
    """An exact bound reader remains authoritative when vectors are foreign-only/unavailable."""
    monkeypatch.setattr(hybrid, "_STORE", hybrid.MemoryHybridStore())
    monkeypatch.setattr(hybrid, "_revalidate_cache_generation", lambda: None)
    row = _published_row()
    ref, reader = _reader_for(monkeypatch, row, episode_id="episode-a")
    hybrid._STORE.add_document(
        doc_id="foreign-projection",
        text="foreign projection",
        source_ref="foreign-projection",
        payload={"domain": "work", "vault_binding_id": "binding-b", "provenance_ref": ref},
    )

    class UnavailableIndex:
        def count_vectors_for_bindings(self, binding_ids=None) -> int:
            raise RuntimeError("vector index unavailable")

    response = retrieve(
        RetrievalRequest(
            query="episode-a",
            scope="work",
            artifact_ids=(ref,),
            artifact_binding_ids=("binding-a",),
            evidence_reader=reader,
        ),
        index_port=UnavailableIndex(),
    )

    assert [hit.object_id for hit in response.hits] == [ref]
    assert response.hits[0].text == "published observation"
    assert response.index_readiness is not None
    assert response.index_readiness.state == "ready"
    assert response.index_readiness.indexed_documents_for_context == 0
    assert response.index_readiness.indexed_documents_total == 0
    assert "foreign-projection" not in str(response.metadata)


def test_unowned_cached_source_is_not_fallback_when_index_unavailable(monkeypatch) -> None:
    """An exact reader result survives; an unowned cache hit does not."""
    monkeypatch.setattr(hybrid, "_STORE", hybrid.MemoryHybridStore())
    monkeypatch.setattr(hybrid, "_revalidate_cache_generation", lambda: None)
    row = _published_row()
    ref, reader = _reader_for(monkeypatch, row, episode_id="episode-a")
    assert reader.owns(ref)
    assert not reader.owns("cached-note")
    hybrid._STORE.add_document(
        doc_id="cached-note",
        text="same-binding cached note",
        source_ref="cached-note",
        payload={"domain": "work", "vault_binding_id": "binding-a"},
    )

    class UnavailableIndex:
        calls = 0

        def count_vectors_for_bindings(self, binding_ids=None) -> int:
            self.calls += 1
            raise RuntimeError("vector index unavailable")

    index = UnavailableIndex()
    response = retrieve(
        RetrievalRequest(
            query="episode-a",
            scope="work",
            artifact_ids=(ref, "cached-note"),
            artifact_binding_ids=("binding-a",),
            evidence_reader=reader,
        ),
        index_port=index,
    )

    assert index.calls == 1
    assert response.index_readiness is not None
    assert response.index_readiness.state == "unavailable"
    assert [hit.object_id for hit in response.hits] == [ref]
    assert all(hit.object_id != "cached-note" for hit in response.hits)


def test_retrieval_consumer_accepts_a_different_bound_reader(monkeypatch) -> None:
    monkeypatch.setattr(hybrid, "_STORE", hybrid.MemoryHybridStore())
    monkeypatch.setattr(hybrid, "_revalidate_cache_generation", lambda: None)
    record = EvidenceRecord(
        artifact_ref="source:alternate", object_id="source:alternate", text="alternate source",
        scope="work", binding_id="binding-a", payload={"domain": "work"},
    )
    response = retrieve(RetrievalRequest(
        query="episode-a", scope="work", artifact_ids=(record.artifact_ref,),
        artifact_binding_ids=("binding-a",), evidence_reader=_BoundReader(
            ref=record.artifact_ref, record=record
        ),
    ))
    assert response.hits[0].text == "alternate source"


def test_retrieval_has_no_episode_debrief_or_private_episode_scope_import() -> None:
    source = Path(hybrid.__file__).read_text(encoding="utf-8")
    assert "app.episode_debrief" not in source
    assert "_DEFAULT_SCOPE" not in source
