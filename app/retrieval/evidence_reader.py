"""Substitutable exact-source evidence reader contract for Retrieval."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class EvidenceRecord:
    """A source-owned, already-validated record admitted for exact lookup.

    Retrieval consumes this normalized shape only.  Source-specific envelopes,
    membership queries and raw representation changes stay behind the reader.
    """

    artifact_ref: str
    object_id: str
    text: str
    scope: str
    binding_id: str
    source_ref: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    evidence_role: str = "background"


class EvidenceReader(Protocol):
    """Read exact, already-bound sources without ranking or substitution."""

    def owns(self, artifact_id: str) -> bool:
        """Say whether this reader is authoritative for an exact source id."""
        ...

    def read(self, artifact_ids: Sequence[str]) -> Sequence[EvidenceRecord]:
        ...


# Name the composition boundary explicitly for callers that describe the
# implementation rather than the capability it supplies.
BoundEvidenceReader = EvidenceReader


__all__ = ["BoundEvidenceReader", "EvidenceReader", "EvidenceRecord"]
