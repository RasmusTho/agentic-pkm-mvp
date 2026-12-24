"""Compatibility exports for the settings-owned retrieval tuning contract.

Retrieval callers retain the established import path. Effective-value parsing, validation, cache
identity, and reload behavior are owned by :mod:`app.settings.retrieval_tuning`.
"""

from app.settings.retrieval_tuning import (
    RetrievalStrategyNotImplementedError,
    RetrievalTuningError,
    get_effective_retrieval_tuning,
    reset_retrieval_tuning_cache,
    resolve_retrieval_tuning,
)
from app.settings import runtime
from app.settings.models import RetrievalTuning


def get_retrieval_tuning() -> RetrievalTuning:
    """Return the settings owner's effective tuning for the current bundle."""

    return get_effective_retrieval_tuning(runtime.get_settings_bundle())

__all__ = [
    "RetrievalTuningError",
    "RetrievalStrategyNotImplementedError",
    "resolve_retrieval_tuning",
    "get_retrieval_tuning",
    "reset_retrieval_tuning_cache",
]
