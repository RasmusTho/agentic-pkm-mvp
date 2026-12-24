"""Meeting profile over the production retrieval context bundle (#6706)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import app.meeting_context.context_bundle as meeting_bundle
import app.retrieval.capability as capability
import app.retrieval.production_bundle as production_bundle
from app.heimdal.entity_register import (
    KIND_PERSON,
    KIND_PROJECT,
    LIFECYCLE_CANONICAL,
    RegisterEntry,
    entity_note_path,
    render_entity_note,
)
from app.meeting_context.context_bundle import (
    CONTEXT_REFRESH_INTERVAL,
    MeetingBundleRequest,
    MeetingTurn,
    assemble_meeting_bundle,
    authority_at,
    is_current,
)
from app.meeting_context.resolve_context import MeetingContextRequest, resolve_meeting_context
from app.retrieval.hybrid import ScopedRetrieval

T0 = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)


class IndexAdapter:
    """Replaces only the hybrid index search under the real ``retrieve``."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.queries: list[str] = []

    def __call__(self, query: str, **_: Any) -> ScopedRetrieval:
        self.queries.append(query)
        return ScopedRetrieval(
            results=[
                {
                    "id": f"art-{i}",
                    "doc_id": f"doc-{i}",
                    "text": f"text {i}",
                    "score": 1.0 - i * 0.05,
                    "source_ref": f"Projects/orion-{i}.md",
                    "payload": {},
                }
                for i in range(self.n)
            ]
        )


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> IndexAdapter:
    adapter = IndexAdapter(n=7)
    monkeypatch.setattr(capability, "scoped_hybrid_search", adapter)
    return adapter


@pytest.fixture
def resolution(tmp_path: Path):
    for entry in (
        RegisterEntry(entity_id="ent:anna-berg", kind=KIND_PERSON, label="Anna Berg", lifecycle=LIFECYCLE_CANONICAL),
        RegisterEntry(entity_id="ent:anna-lind", kind=KIND_PERSON, label="Anna Lind", lifecycle=LIFECYCLE_CANONICAL),
        RegisterEntry(entity_id="ent:orion", kind=KIND_PROJECT, label="Orion", lifecycle=LIFECYCLE_CANONICAL),
    ):
        path = tmp_path / entity_note_path(entry.entity_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_entity_note(entry), encoding="utf-8")
    return resolve_meeting_context(
        MeetingContextRequest(participants=["Anna", "Anna Berg", "Okänd"], project="Orion"), vault_root=tmp_path
    )


def _request(resolution, **overrides: Any) -> MeetingBundleRequest:
    values: dict[str, Any] = {
        "meeting_id": "mtg-1",
        "now": T0,
        "agenda": "Budget review",
        "resolution": resolution,
        "recent_turns": (
            MeetingTurn("t-old", "earlier topic", T0 - CONTEXT_REFRESH_INTERVAL - timedelta(seconds=5)),
            MeetingTurn("t-new", "what did we decide on the launch date", T0 - timedelta(seconds=10)),
        ),
    }
    values.update(overrides)
    return MeetingBundleRequest(**values)


def test_may_write_false(index: IndexAdapter, resolution) -> None:
    for request in (_request(resolution), _request(None, recent_turns=(), agenda="")):
        bundle = assemble_meeting_bundle(request).bundle
        assert bundle.authority.may_write is False
        assert bundle.authority.may_propose is False
        assert authority_at(bundle, T0).may_write is False


def test_exclusions_have_reasons(index: IndexAdapter, resolution) -> None:
    bundle = assemble_meeting_bundle(_request(resolution, selected_cap=5)).bundle
    excluded = {item.artifact_id: item.reason for item in bundle.excluded}
    assert all(reason and reason.strip() for reason in excluded.values())
    # Unselected ranked hits, the ambiguous and unresolved references, and the old turn.
    assert {"art-5", "art-6"} <= excluded.keys()
    assert "ranked below the meeting selection cap" in excluded["art-5"]
    reference_reasons = [r for k, r in excluded.items() if k.startswith("meeting-reference:participant:")]
    assert len(reference_reasons) == 2
    assert any("ambiguous" in r for r in reference_reasons)
    assert any("unresolved" in r for r in reference_reasons)
    assert "outside the 120 s" in excluded["meeting-turn:t-old"]
    assert {item.artifact_id for item in bundle.included} == {f"art-{i}" for i in range(5)}


def test_expired_bundle_no_authority(index: IndexAdapter, resolution) -> None:
    bundle = assemble_meeting_bundle(_request(resolution)).bundle
    assert bundle.expiry.stale_after == T0 + CONTEXT_REFRESH_INTERVAL
    assert is_current(bundle, T0 + timedelta(seconds=30))
    assert authority_at(bundle, T0 + timedelta(seconds=30)).may_answer is True

    later = T0 + CONTEXT_REFRESH_INTERVAL + timedelta(seconds=30)
    assert not is_current(bundle, later)
    expired = authority_at(bundle, later)
    assert not any(expired.model_dump().values())
    # Still inspectable for audit after expiry.
    assert bundle.included and bundle.excluded

    # A bundle with no expiry posture never carries current authority.
    no_expiry = bundle.model_copy(update={"expiry": bundle.expiry.model_copy(update={"stale_after": None})})
    assert not any(authority_at(no_expiry, T0).model_dump().values())


def test_bundle_built_from_production_retrieval(
    index: IndexAdapter, resolution, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The profile is bound to the real production functions, not local copies.
    assert meeting_bundle.retrieve is capability.retrieve
    assert meeting_bundle.emit_bundle_from_response is production_bundle.emit_bundle_from_response

    emitted: list[str] = []
    real_emit = production_bundle.emit_retrieval_bundle

    def spy(response, **kwargs):
        result = real_emit(response, **kwargs)
        emitted.append(result.bundle.id)
        return result

    monkeypatch.setattr(production_bundle, "emit_retrieval_bundle", spy)
    result = assemble_meeting_bundle(_request(resolution))

    # Only the index adapter was replaced: the real retrieve() and the real
    # emission/conformance/receipt path produced the bundle.
    assert len(index.queries) == 1
    query = index.queries[0]
    assert "Budget review" in query and "Anna Berg" in query and "Orion" in query
    assert "launch date" in query
    assert "earlier topic" not in query
    assert emitted == [result.bundle.id]
    assert result.receipt.bundle_id == result.bundle.id
    assert result.receipt.event == "created"
    assert result.bundle.trigger.type == "meeting_turn"
    assert result.bundle.scope.project == "ent:orion"
    assert all(item.provenance and item.provenance.origin == "retrieval" for item in result.bundle.included)
