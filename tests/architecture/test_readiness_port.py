"""Readiness stays below retrieval and is replaceable through one count-only port."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.api.app import app
from app.retrieval import capability
from app.retrieval.capability import (
    RetrievalRequest,
    RetrievalViewFreshness,
    index_readiness,
    retrieve,
)
from app.vault.active_context_v1 import (
    ActiveContextBinding,
    ActiveContextSetV1,
    PrincipalContext,
    WorkspaceState,
)
from scripts import package_registry as pr

REPO_ROOT = Path(__file__).resolve().parents[2]
_FOREIGN_ID = "00000000-0000-0000-0000-000000000001"
_LOCAL_ID = "00000000-0000-0000-0000-000000000002"


@pytest.fixture(autouse=True)
def _isolated_memory_owner(monkeypatch):
    from app.retrieval import hybrid
    from app.stores import reset_memory_store_backend

    monkeypatch.setenv("STORE_BACKEND", "memory")
    reset_memory_store_backend()
    hybrid.get_store().set_documents([])
    hybrid.reset_durable_rebuild_state()
    yield
    reset_memory_store_backend()
    hybrid.get_store().set_documents([])
    hybrid.reset_durable_rebuild_state()


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _registry(*packages: tuple[str, str]) -> pr.Registry:
    return pr.Registry(
        packages={
            name: pr.Package(
                name=name,
                layer=layer,
                status="canonical",
                owner="builder-system",
                note="",
            )
            for name, layer in packages
        },
        baseline=(),
    )


def _context() -> ActiveContextSetV1:
    return ActiveContextSetV1(
        context_id="ctx-readiness",
        generation=3,
        workspace=WorkspaceState.none(),
        scope="core",
        sphere_memberships=(),
        situated_identity=None,
        principal_context=PrincipalContext("operator", "human", "trusted_loopback"),
        instance_identity="instance-readiness",
        source_bindings=(ActiveContextBinding("binding-a", 1, "epoch-a"),),
        registry_revision=1,
        authorization_epoch="epoch-a",
        selection_provenance="session_selection",
    )


def _seed_memory_index(monkeypatch, *, include_local: bool = True) -> None:
    from uuid import UUID

    from app.components.embeddings import EmbeddingIdentity
    from app.retrieval import hybrid
    from app.stores import get_vector_index, reset_memory_store_backend

    monkeypatch.setenv("STORE_BACKEND", "memory")
    hybrid.get_store().set_documents([])
    hybrid.reset_durable_rebuild_state()
    reset_memory_store_backend()
    index = get_vector_index()
    identity = EmbeddingIdentity(provider="mock", model="readiness-test", dim=2, normalize=False)
    rows = [("binding-b", 1, [1.0, 0.0], "strong foreign hit")]
    if include_local:
        rows.append(("binding-a", 2, [0.0, 1.0], "in-scope hit"))
    for binding, numeric_id, embedding, text in rows:
        index.upsert(
            UUID(int=numeric_id),
            kind="note",
            source_ref=f"unit-test://{numeric_id}",
            payload={"domain": "core", "text": text, "vault_binding_id": binding},
            embedding=embedding,
            model=identity.model,
            identity=identity,
        )
    hybrid.rebuild_from_durable_index(force=True)


def test_readiness_port_contract(monkeypatch, tmp_path: Path) -> None:
    report = pr.cycle_report(pr.load_registry(), REPO_ROOT)
    edges = {tuple(edge) for edge in report["module_graph"]["edges"]}
    assert ("app.retrieval.capability", "app.search.service") not in edges
    assert ("app.retrieval.capability", "app.index.readiness_adapter") not in edges
    assert ("app.retrieval.capability", "app.services.indexer") in edges
    assert ("app.services.indexer", "app.stores") in edges

    injected_root = tmp_path / "reverse_import"
    registry = _registry(("services", "execution"), ("retrieval", "cognition"))
    _write(injected_root, "app/services/__init__.py", "")
    _write(injected_root, "app/retrieval/__init__.py", "")
    _write(
        injected_root,
        "app/services/indexer.py",
        "def count_vectors_for_bindings(binding_ids=None): ...\n",
    )
    _write(
        injected_root,
        "app/retrieval/capability.py",
        "from app.services.indexer import count_vectors_for_bindings\n",
    )
    before = pr.cycle_report(registry, injected_root)
    _write(
        injected_root,
        "app/services/indexer.py",
        "from app.retrieval.capability import retrieve\n"
        "def count_vectors_for_bindings(binding_ids=None): ...\n",
    )
    after = pr.cycle_report(registry, injected_root)
    before_violations = {
        (rule, source, target)
        for source, target in before["module_graph"]["edges"]
        if (rule := pr.violated_rule(registry, source, target)) is not None
    }
    after_violations = {
        (rule, source, target)
        for source, target in after["module_graph"]["edges"]
        if (rule := pr.violated_rule(registry, source, target)) is not None
    }
    assert after_violations - before_violations == {
        ("execution-forward-only", "app.services.indexer", "app.retrieval.capability")
    }

    _seed_memory_index(monkeypatch)
    source_before = Path(capability.__file__).read_bytes()
    context = _context()

    class ReadinessOnlyIndex:
        """Substitute exposes readiness counts and no ranking/cache operations."""

        def __init__(self) -> None:
            self.scopes: list[tuple[str, ...] | None] = []

        def count_vectors_for_bindings(self, binding_ids=None) -> int:
            self.scopes.append(None if binding_ids is None else tuple(binding_ids))
            return 2 if binding_ids is None else int("binding-a" in binding_ids)

    substitute = ReadinessOnlyIndex()
    assert not hasattr(substitute, "search")
    assert not hasattr(substitute, "generation")
    assert not hasattr(substitute, "all_rows")

    bound_readiness = index_readiness(active_context=context, index_port=substitute)
    assert bound_readiness.state == "ready"
    assert bound_readiness.indexed_documents_for_context == 1
    assert bound_readiness.indexed_documents_total == 1
    assert substitute.scopes[:2] == [None, ("binding-a",)]

    request = RetrievalRequest(
        query="readiness replacement",
        query_vector=[1.0, 0.0],
        scope="core",
        active_context=context,
    )
    normal = retrieve(request)
    swapped = retrieve(request, index_port=substitute)
    assert [hit.doc_id for hit in normal.hits] == [hit.doc_id for hit in swapped.hits] == [_LOCAL_ID]
    assert [hit.score for hit in normal.hits] == [hit.score for hit in swapped.hits]
    assert normal.hits[0].payload["vault_binding_id"] == "binding-a"
    assert normal.index_readiness == swapped.index_readiness
    assert normal.index_readiness is not None and normal.index_readiness.state == "ready"
    assert Path(capability.__file__).read_bytes() == source_before

    class EmptyIndex:
        def count_vectors_for_bindings(self, binding_ids=None) -> int:
            return 0

    assert index_readiness(index_port=EmptyIndex()).state == "empty"
    empty_bound = index_readiness(binding_ids=(), index_port=EmptyIndex())
    assert empty_bound.state == "empty"
    assert empty_bound.indexed_documents_total == 0

    for freshness, expected in (("stale", "stale"), ("partial", "partial")):
        response = retrieve(
            RetrievalRequest(
                query="readiness replacement",
                query_vector=[1.0, 0.0],
                scope="core",
                active_context=context,
                view_freshness=RetrievalViewFreshness(freshness),
            ),
            index_port=substitute,
        )
        assert response.index_readiness is not None
        assert response.index_readiness.state == expected


def test_readiness_port_failure_boundary(monkeypatch) -> None:
    _seed_memory_index(monkeypatch)
    context = _context()

    stronger_foreign = retrieve(
        RetrievalRequest(
            query="foreign hit",
            query_vector=[1.0, 0.0],
            scope="core",
            active_context=context,
        )
    )
    assert [hit.doc_id for hit in stronger_foreign.hits] == [_LOCAL_ID]
    assert all(hit.doc_id != _FOREIGN_ID for hit in stronger_foreign.hits)

    _seed_memory_index(monkeypatch, include_local=False)
    wrong_scope = index_readiness(active_context=context)
    explicit_wrong_scope = index_readiness(binding_ids=("binding-a",))
    empty_binding_wrong_scope = index_readiness(binding_ids=())
    assert wrong_scope.state == "wrong_scope"
    assert explicit_wrong_scope == wrong_scope
    assert empty_binding_wrong_scope.state == "wrong_scope"
    assert wrong_scope.indexed_documents_for_context == 0
    assert wrong_scope.indexed_documents_total == 0
    assert explicit_wrong_scope.indexed_documents_total == 0
    assert empty_binding_wrong_scope.indexed_documents_total == 0
    assert _FOREIGN_ID not in json.dumps(wrong_scope.to_dict())
    foreign_only = retrieve(
        RetrievalRequest(
            query="foreign hit",
            query_vector=[1.0, 0.0],
            scope="core",
            active_context=context,
        )
    )
    assert foreign_only.index_readiness is not None
    assert foreign_only.index_readiness.state == "wrong_scope"
    assert foreign_only.hits == []
    assert _FOREIGN_ID not in json.dumps(foreign_only.metadata)

    _seed_memory_index(monkeypatch)

    class UnavailableIndex:
        def count_vectors_for_bindings(self, binding_ids=None) -> int:
            raise RuntimeError("index owner unavailable")

    failed = retrieve(
        RetrievalRequest(
            query="foreign hit",
            query_vector=[1.0, 0.0],
            scope="core",
            active_context=context,
        ),
        index_port=UnavailableIndex(),
    )
    assert failed.index_readiness is not None
    assert failed.index_readiness.state == "unavailable"
    assert failed.hits == []
    failure_payload = {
        "readiness": failed.index_readiness.to_dict(),
        "metadata": failed.metadata,
        "diagnostics": failed.diagnostics,
        "hits": [hit.to_hybrid_dict() for hit in failed.hits],
    }
    assert _FOREIGN_ID not in json.dumps(failure_payload)
    assert _LOCAL_ID not in json.dumps(failure_payload)

    monkeypatch.setattr(
        "app.instance.context_settings.resolve_context_settings",
        lambda *_args, **_kwargs: SimpleNamespace(cache_bundle_digest="bundle", retrieval_tuning=None),
    )
    from app.operations.read_operations import _search_owner

    operation = _search_owner(
        SimpleNamespace(arguments={"query": "foreign hit", "limit": 10}, request_id="op-readiness"),
        context,
        (),
        object(),
        lambda **kwargs: retrieve(
            RetrievalRequest(
                query=kwargs["query"],
                k=kwargs["k"],
                query_vector=[1.0, 0.0],
                scope=kwargs["scope"],
                active_context=kwargs["active_context"],
            ),
            index_port=UnavailableIndex(),
        ),
    )
    assert operation.state == "index_unavailable"
    assert operation.items == ()

    import app.api.routes.ask as ask_module

    monkeypatch.setattr(
        ask_module,
        "warm_retrieval_cache",
        lambda: index_readiness(active_context=context, index_port=UnavailableIndex()),
    )
    monkeypatch.setattr(
        ask_module,
        "run_ask_graph",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("ASK ran without index truth")),
    )
    ask_module._HYBRID_WARMED = False
    try:
        response = TestClient(app).post("/api/ask", json={"question": "foreign hit"})
    finally:
        ask_module._HYBRID_WARMED = False
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "index_unavailable"
