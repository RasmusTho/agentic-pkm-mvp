"""Production binding for retrieval's read-only index readiness port."""

from __future__ import annotations

from app.index.readiness_port import IndexReadinessPort


def get_index_readiness_port() -> IndexReadinessPort:
    """Return the durable index owner through its narrow readiness contract."""

    # Keep the source edge explicit in the package graph while resolving the
    # existing store owner only when readiness is actually requested.
    from app.stores import get_vector_index

    return get_vector_index()
