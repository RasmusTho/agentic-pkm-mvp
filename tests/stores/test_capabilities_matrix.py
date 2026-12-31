from __future__ import annotations

import pytest

from app.stores.memory import MemoryObjectStore, MemoryRelationIndex, MemoryVectorIndex

CONTRACTS = {
    "ObjectStore": ("get", "put", "list_by_kind"),
    "VectorIndex": ("upsert", "search"),
    "RelationIndex": ("link", "neighbors", "has_any"),
}


def _assert_methods(obj, methods):
    for method in methods:
        assert hasattr(obj, method), f"{obj.__class__.__name__} missing {method}"


def test_memory_store_capabilities() -> None:
    _assert_methods(MemoryObjectStore(), CONTRACTS["ObjectStore"])
    _assert_methods(MemoryVectorIndex(), CONTRACTS["VectorIndex"])
    _assert_methods(MemoryRelationIndex(), CONTRACTS["RelationIndex"])


@pytest.mark.pg
def test_pg_store_capabilities() -> None:
    from app.stores.pg import PgObjectStore, PgRelationIndex, PgVectorIndex

    _assert_methods(PgObjectStore(), CONTRACTS["ObjectStore"])
    _assert_methods(PgVectorIndex(), CONTRACTS["VectorIndex"])
    _assert_methods(PgRelationIndex(), CONTRACTS["RelationIndex"])
