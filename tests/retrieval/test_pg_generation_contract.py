"""Generation invalidation must describe the same rows the retrieval cache loads.

The PG fixture creates a unique disposable schema inside an explicit local
``app_test`` database. It never truncates the caller's database or uses a
runtime/user-data connection.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from app.components.embeddings import EmbeddingIdentity
from app.db.dsn import resolve_dsn
from app.retrieval import hybrid
from app.stores import pg as pg_store

pytestmark = pytest.mark.pg

PRIMARY = EmbeddingIdentity(provider="mock", model="generation-test", dim=4, normalize=False)
QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0]


def _dsn_with_search_path(dsn: str, schema: str) -> str:
    parts = urlsplit(dsn)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["options"] = f"-csearch_path={schema},public"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


@pytest.fixture
def isolated_pg_index(monkeypatch: pytest.MonkeyPatch):
    base_dsn = resolve_dsn()
    if not base_dsn:
        pytest.skip("explicit disposable PostgreSQL app_test DSN is not configured")
    target = conninfo_to_dict(base_dsn)
    host = str(target.get("host", "") or "").strip("[]").lower()
    database = str(target.get("dbname", "") or "")
    try:
        port = int(target.get("port", "5432") or "5432")
    except ValueError:
        pytest.skip("PostgreSQL target is not a recognized disposable app_test endpoint")
    if database != "app_test" or host not in {"localhost", "127.0.0.1", "::1"} or port not in {5432, 15434}:
        pytest.skip("generation contract requires the isolated local app_test PostgreSQL service")

    schema = f"pgtest_generation_{uuid4().hex}"
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    isolated_dsn = _dsn_with_search_path(base_dsn, schema)

    monkeypatch.setenv("DATABASE_URL", isolated_dsn)
    monkeypatch.setenv("DB_DSN", isolated_dsn)
    monkeypatch.setenv("STORE_BACKEND", "pg")
    monkeypatch.setenv("STORE_SCHEMA_AUTOCREATE", "1")
    monkeypatch.setenv("EMBED_DIM", str(PRIMARY.dim))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.delenv("ASK_DOMAIN_SCOPE", raising=False)
    monkeypatch.setattr(pg_store, "_TABLES_READY", False)

    from app import stores as stores_module

    index = pg_store.PgVectorIndex(vault_binding_id=f"binding-{uuid4().hex}")
    monkeypatch.setattr(stores_module, "get_vector_index", lambda: index)
    monkeypatch.setattr(hybrid, "get_embedding_identity", lambda: PRIMARY)
    hybrid.get_store().set_documents([])
    hybrid.reset_durable_rebuild_state()
    try:
        yield index
    finally:
        hybrid.get_store().set_documents([])
        hybrid.reset_durable_rebuild_state()
        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _upsert(
    index: pg_store.PgVectorIndex,
    text: str,
    *,
    object_id=None,
    identity: EmbeddingIdentity = PRIMARY,
) -> object:
    oid = object_id or uuid4()
    index.upsert(
        object_id=oid,
        kind="note",
        source_ref=f"synthetic://{text.replace(' ', '-')}",
        payload={"text": text, "content": text},
        embedding=QUERY_VECTOR,
        model=identity.model,
        identity=identity,
    )
    return oid


def _due_check() -> None:
    # Simulate the passage of the normal minimum interval without changing its
    # production floor or sleeping during the test.
    hybrid._LAST_GENERATION_CHECK_MONOTONIC = 0.0


def _search(query: str) -> list[dict]:
    return hybrid.hybrid_search(query, k=8, query_vector=QUERY_VECTOR)


def test_vector_generation_contract(monkeypatch: pytest.MonkeyPatch, isolated_pg_index) -> None:
    """The unchanged consumer compares the token for the exact loaded row set."""
    from app import stores as stores_module
    from app.stores.memory import MemoryVectorIndex

    memory = MemoryVectorIndex()
    memory_row = _upsert(memory, "memory generation control")
    monkeypatch.setattr(stores_module, "get_vector_index", lambda: memory)
    memory_reads = {"count": 0}
    memory_all_rows = memory.all_rows

    def count_memory_rows():
        memory_reads["count"] += 1
        return memory_all_rows()

    monkeypatch.setattr(memory, "all_rows", count_memory_rows)
    assert hybrid.rebuild_from_durable_index() == 1
    assert str(memory_row) in {hit["doc_id"] for hit in _search("memory generation control")}
    for _ in range(2):
        _due_check()
        assert str(memory_row) in {hit["doc_id"] for hit in _search("memory generation control")}
    assert memory_reads["count"] == 1, "unchanged memory generation must not reload durable rows"

    index = isolated_pg_index
    pg_row = _upsert(index, "postgres generation control")
    monkeypatch.setattr(stores_module, "get_vector_index", lambda: index)
    pg_reads = {"count": 0}
    pg_all_rows = index.all_rows_for_bindings

    def count_pg_rows(binding_ids=None):
        pg_reads["count"] += 1
        return pg_all_rows(binding_ids)

    monkeypatch.setattr(index, "all_rows_for_bindings", count_pg_rows)
    hybrid.get_store().set_documents([])
    hybrid.reset_durable_rebuild_state()
    assert hybrid.rebuild_from_durable_index() == 1
    assert str(pg_row) in {hit["doc_id"] for hit in _search("postgres generation control")}
    assert hybrid._REBUILD_GENERATION == index.generation_for_bindings(None)
    for _ in range(2):
        _due_check()
        assert str(pg_row) in {hit["doc_id"] for hit in _search("postgres generation control")}
    assert pg_reads["count"] == 1, (
        "two due checks against unchanged PostgreSQL rows and identity must not "
        "perform another full-row cache load"
    )


def test_vector_generation_failure_boundary(monkeypatch: pytest.MonkeyPatch, isolated_pg_index) -> None:
    """Committed changes, identity repins, and read/write races stay visible and fail safe."""
    from app import stores as stores_module

    index = isolated_pg_index
    binding_a = index.vault_binding_id
    binding_b = f"binding-{uuid4().hex}"
    index_b = pg_store.PgVectorIndex(vault_binding_id=binding_b)
    row_a = _upsert(index, "alpha before changes")
    monkeypatch.setattr(stores_module, "get_vector_index", lambda: index)

    reads = {"count": 0}
    all_rows = index.all_rows_for_bindings

    def count_rows(binding_ids=None):
        reads["count"] += 1
        return all_rows(binding_ids)

    monkeypatch.setattr(index, "all_rows_for_bindings", count_rows)
    assert hybrid.rebuild_from_durable_index() == 1
    assert str(row_a) in {hit["doc_id"] for hit in _search("alpha before changes")}
    assert reads["count"] == 1

    scoped_a_before = index.generation_for_bindings((binding_a,))
    all_before_b = index.generation_for_bindings(None)
    row_b = _upsert(index_b, "binding b content")
    assert index.generation_for_bindings((binding_a,)) == scoped_a_before
    assert index.generation_for_bindings(None) != all_before_b
    _due_check()
    assert str(row_b) in {hit["doc_id"] for hit in _search("binding b content")}

    upserted = _upsert(index, "gamma committed upsert")
    _due_check()
    assert str(upserted) in {hit["doc_id"] for hit in _search("gamma committed upsert")}
    assert index.purge_vectors(upserted, view="note") == 1
    _due_check()
    assert str(upserted) not in {hit["doc_id"] for hit in _search("gamma committed upsert")}

    before_repin = index.generation_for_bindings((binding_a,))
    repinned = EmbeddingIdentity(provider="mock", model="repinned-generation-test", dim=4, normalize=False)
    with psycopg.connect(resolve_dsn()) as conn:
        conn.execute(
            "UPDATE vector_index_meta SET identity_json = %s, updated_at = now() "
            "WHERE vault_binding_id = %s AND id = 1",
            (json.dumps(asdict(repinned)), binding_a),
        )
    assert index.generation_for_bindings((binding_a,)) != before_repin
    prior_reads = reads["count"]
    _due_check()
    assert str(row_a) in {hit["doc_id"] for hit in _search("alpha before changes")}
    assert reads["count"] == prior_reads + 1, "identity-only repin must rebuild cached rows"

    trigger = _upsert(index, "race trigger row", identity=repinned)
    raced = uuid4()
    original_loader = index.all_rows_for_bindings
    injected = {"done": False}

    def write_during_snapshot(binding_ids=None):
        rows = original_loader(binding_ids)
        if binding_ids is None and not injected["done"]:
            injected["done"] = True
            _upsert(index, "concurrent write during rebuild", object_id=raced, identity=repinned)
        return rows

    monkeypatch.setattr(index, "all_rows_for_bindings", write_during_snapshot)
    _due_check()
    assert str(trigger) in {hit["doc_id"] for hit in _search("race trigger row")}
    assert str(raced) not in {doc.doc_id for doc in hybrid.get_store().all()}
    _due_check()
    assert str(raced) in {hit["doc_id"] for hit in _search("concurrent write during rebuild")}

    index.purge_vectors(row_a, view="note")
    index_b.purge_vectors(row_b, view="note")
    index.purge_vectors(trigger, view="note")
    index.purge_vectors(raced, view="note")
    assert hybrid.rebuild_from_durable_index(force=True) == 0
    empty_generation = index.generation_for_bindings(None)
    assert empty_generation and empty_generation == hybrid._REBUILD_GENERATION
    prior_reads = reads["count"]
    generation_for_bindings = index.generation_for_bindings

    def unavailable(_binding_ids=None):
        raise RuntimeError("synthetic generation lookup unavailable")

    monkeypatch.setattr(index, "generation_for_bindings", unavailable)
    _due_check()
    with pytest.raises(RuntimeError, match="generation lookup unavailable"):
        hybrid._revalidate_cache_generation()
    assert reads["count"] == prior_reads
    assert hybrid._LAST_GENERATION_CHECK_MONOTONIC == 0.0

    monkeypatch.setattr(index, "generation_for_bindings", generation_for_bindings)
    hybrid._revalidate_cache_generation()
    assert reads["count"] == prior_reads, "an empty index is a valid generation, not an outage"
    assert hybrid.get_store().all() == []
