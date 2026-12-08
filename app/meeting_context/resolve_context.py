"""Read-only `resolve_meeting_context` capability (MCA-S1, #6701).

Resolves the participant names and project reference the user typed at
meeting start (owner decision D7: no calendar provider) against the vault's
entity register notes. Every typed reference comes back as exactly one of
three states:

- ``resolved``: exactly one exact label/alias match of the expected kind;
- ``ambiguous``: candidates exist but no single exact match does, so no
  winner is asserted (a partial name match is never promoted to fact);
- ``unresolved``: no candidate; no entity is invented or minted.

Unlike ``EntityRegister.resolve`` (which mints a provisional entity for an
unknown surface form), this capability only reads. It takes a vault root and
an optional register directory; it has no write guard, database connection,
outbox, or note-write dependency. The contract is recorded in
``docs/CAPABILITY_CONTRACT_MODEL.md`` (Meeting-context resolution).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

import yaml

from app.heimdal.entity_register import (
    DEFAULT_REGISTER_DIR,
    KIND_PERSON,
    KIND_PROJECT,
    LIFECYCLE_CANONICAL,
    LIFECYCLE_MERGED,
    RegisterEntry,
    entity_note_path,
)

logger = logging.getLogger(__name__)

CAPABILITY_NAME = "resolve_meeting_context"
CAPABILITY_VERSION = "1"

ResolutionState = Literal["resolved", "ambiguous", "unresolved"]
RegisterStatus = Literal["ok", "partial", "missing"]
ReferenceRole = Literal["participant", "project"]

# Confidence by match strength and entity lifecycle. A provisional entity is
# itself an unconfirmed identity, so it never reaches canonical confidence.
_CONFIDENCE = {
    ("exact", True): 1.0,
    ("exact", False): 0.6,
    ("partial", True): 0.5,
    ("partial", False): 0.3,
}

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class SourceRef:
    """Where a candidate came from: the register note backing the entity."""

    entity_id: str
    note_path: str


@dataclass(frozen=True)
class Candidate:
    entity_id: str
    label: str
    kind: str
    match: Literal["exact", "partial"]
    confidence: float
    source: SourceRef


@dataclass(frozen=True)
class ReferenceResolution:
    """One typed reference and its three-state outcome."""

    surface_form: str
    role: ReferenceRole
    state: ResolutionState
    confidence: float
    candidates: tuple[Candidate, ...]

    @property
    def entity_id(self) -> str | None:
        """The resolved entity id; ``None`` unless the state is ``resolved``."""
        return self.candidates[0].entity_id if self.state == "resolved" else None


@dataclass(frozen=True)
class MeetingContextRequest:
    participants: Sequence[str] = ()
    project: str | None = None
    description: str = ""


@dataclass(frozen=True)
class MeetingContextResolution:
    references: tuple[ReferenceResolution, ...]
    register_status: RegisterStatus
    skipped_note_count: int
    capability: str = CAPABILITY_NAME
    capability_version: str = CAPABILITY_VERSION

    def for_role(self, role: ReferenceRole) -> tuple[ReferenceResolution, ...]:
        return tuple(ref for ref in self.references if ref.role == role)


def _normalize(value: str) -> str:
    return " ".join(value.split()).casefold()


def _tokens(value: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(value.casefold()))


def _read_register(vault_root: Path, register_dir: str) -> tuple[list[RegisterEntry], RegisterStatus, int]:
    """Parse register notes read-only. A malformed note is skipped and counted,
    so one bad note never hides healthy entities; the status says so."""
    root = vault_root / register_dir
    if not root.is_dir():
        return [], "missing", 0
    entries: list[RegisterEntry] = []
    skipped = 0
    for note_path in sorted(root.glob("*.md")):
        try:
            text = note_path.read_text(encoding="utf-8")
            if not text.startswith("---"):
                raise ValueError("missing frontmatter")
            _, _, rest = text.partition("---\n")
            frontmatter_text, _, _ = rest.partition("\n---")
            data = yaml.safe_load(frontmatter_text)
            if not isinstance(data, dict) or not data.get("entity_id"):
                raise ValueError("missing entity_id")
            entry = RegisterEntry.from_frontmatter(data)
            if entity_note_path(entry.entity_id, register_dir=register_dir) != (
                note_path.relative_to(vault_root).as_posix()
            ):
                raise ValueError("note identity disagrees with its path")
        except Exception:  # noqa: BLE001 - any unreadable note is skipped, never fatal
            skipped += 1
            continue
        entries.append(entry)
    return entries, ("partial" if skipped else "ok"), skipped


def _candidates_for(
    surface_form: str, kind: str, entries: Sequence[RegisterEntry], register_dir: str
) -> tuple[Candidate, ...]:
    needle = _normalize(surface_form)
    needle_tokens = _tokens(surface_form)
    found: list[Candidate] = []
    for entry in entries:
        if entry.kind != kind or entry.lifecycle == LIFECYCLE_MERGED:
            continue
        names = [entry.label, *entry.aliases]
        if any(_normalize(name) == needle for name in names if name):
            match: Literal["exact", "partial"] = "exact"
        elif needle_tokens and any(needle_tokens <= _tokens(name) for name in names if name):
            match = "partial"
        else:
            continue
        found.append(
            Candidate(
                entity_id=entry.entity_id,
                label=entry.label,
                kind=entry.kind,
                match=match,
                confidence=_CONFIDENCE[(match, entry.lifecycle == LIFECYCLE_CANONICAL)],
                source=SourceRef(
                    entity_id=entry.entity_id,
                    note_path=entity_note_path(entry.entity_id, register_dir=register_dir),
                ),
            )
        )
    found.sort(key=lambda c: (-c.confidence, c.entity_id))
    return tuple(found)


def _resolve_one(
    surface_form: str, role: ReferenceRole, kind: str, entries: Sequence[RegisterEntry], register_dir: str
) -> ReferenceResolution:
    candidates = _candidates_for(surface_form, kind, entries, register_dir)
    if not candidates:
        return ReferenceResolution(surface_form, role, "unresolved", 0.0, ())
    if len(candidates) == 1 and candidates[0].match == "exact":
        return ReferenceResolution(surface_form, role, "resolved", candidates[0].confidence, candidates)
    # Several candidates, or a single partial match: no winner is asserted.
    return ReferenceResolution(surface_form, role, "ambiguous", candidates[0].confidence, candidates)


def resolve_meeting_context(
    request: MeetingContextRequest,
    *,
    vault_root: Path,
    register_dir: str = DEFAULT_REGISTER_DIR,
) -> MeetingContextResolution:
    """Resolve typed meeting participants and project, read-only.

    The free-text ``description`` is accepted for the contract shape but not
    mined for references in v1; only explicitly typed names are resolved.
    """
    started = time.monotonic()
    entries, status, skipped = _read_register(Path(vault_root), register_dir)
    references: list[ReferenceResolution] = []
    for name in request.participants:
        if name and name.strip():
            references.append(_resolve_one(name.strip(), "participant", KIND_PERSON, entries, register_dir))
    if request.project and request.project.strip():
        references.append(_resolve_one(request.project.strip(), "project", KIND_PROJECT, entries, register_dir))
    result = MeetingContextResolution(tuple(references), status, skipped)
    counts: dict[str, Any] = {state: 0 for state in ("resolved", "ambiguous", "unresolved")}
    for ref in references:
        counts[ref.state] += 1
    # Operational metadata only: never names, labels, or meeting text.
    logger.info(
        "resolve_meeting_context",
        extra={
            "capability": CAPABILITY_NAME,
            "register_status": status,
            "skipped_note_count": skipped,
            "reference_count": len(references),
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
            **{f"{state}_count": n for state, n in counts.items()},
        },
    )
    return result
