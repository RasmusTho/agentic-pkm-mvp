"""Read-only contract for reporting durable index readiness."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol


class IndexReadinessPort(Protocol):
    """The minimum index surface required to report scoped readiness."""

    def count_vectors_for_bindings(self, binding_ids: Iterable[str] | None = None) -> int:
        """Count indexed rows visible to the supplied bindings; ``None`` means all."""

        ...
