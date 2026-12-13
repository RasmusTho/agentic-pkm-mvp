"""Read-only retention candidate list on the Companion UI shell (R0-5, #6718)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute

from app.api.routes import companion as companion_routes
from app.retention.assessor import (
    AssessmentRequest,
    EvidenceItem,
    LocalModelBinding,
    RetentionAssessmentRecord,
    assess_artifact,
)
from app.retention.candidates import RetentionLedger
from app.retention.candidates_view import (
    RETENTION_LEDGER_PATH_ENV,
    build_retention_candidates_view,
)
from app.retention.meeting_artifacts import meeting_retention_ledger
from app.retention.policy_profile import load_policy_profile
from companion_ui.workspace.retention_candidates_view import RETENTION_CANDIDATES_ENDPOINT
from companion_ui.workspace.serve_dev_page import make_handler, render_index_html
from tests.companion_ui.test_calibration_revisit_card import _fields

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
AUDIO_CLASS = "meeting_raw_audio"
RATIONALE = "A complete transcript makes the raw audio replaceable."


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FakeLocalModel:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response

    def complete(self, **_kwargs: Any) -> str:
        return json.dumps(self.response)


class _Client:
    pass


def _assess(artifact_id: str, *, at: datetime = T0) -> RetentionAssessmentRecord:
    """A real Low-band, confident record through the production assessor (fake local model)."""
    request = AssessmentRequest(
        artifact_ref={"artifact_id": artifact_id, "version": "v1"},
        artifact_class=AUDIO_CLASS,
        evidence_bundle=(
            EvidenceItem(
                evidence_id="ev-transcript",
                signal="transcript_quality_and_raw_audio_value",
                value="complete transcript, high quality",
            ),
            EvidenceItem(
                evidence_id="ev-access", signal="access_frequency_and_recent_use", value=0
            ),
        ),
        profile_version=1,
        trace_id="trace-1",
    )
    binding = LocalModelBinding(
        client=_FakeLocalModel(
            {
                "score": 0.2,
                "confidence": 0.9,
                "rationale": RATIONALE,
                "evidence_ids": ["ev-transcript", "ev-access"],
                "evidence_conflict": False,
            }
        ),
        model="llama3.1:8b",
    )
    return assess_artifact(request, local_model=binding, clock=lambda: at)


@pytest.fixture
def clock() -> _Clock:
    return _Clock(T0)


@pytest.fixture
def ledger(tmp_path: Path, clock: _Clock) -> RetentionLedger:
    return RetentionLedger(tmp_path / "retention" / "ledger.jsonl", clock=clock)


def _shell_html() -> str:
    return render_index_html(
        api_base_url="http://127.0.0.1:18001", note_path="Notes/note.md", fields=_fields(None)
    )


def _card(html: str) -> str:
    return html.split('data-testid="retention-candidates"')[1].split("</section>")[0]


def _controller(html: str) -> str:
    return html.split("retention-candidates-controller")[1].split("</script>")[0]


def test_lists_candidates_with_rationale(
    ledger: RetentionLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger.record_assessment(_assess("meeting-audio-42"), artifact_class=AUDIO_CLASS)

    view = build_retention_candidates_view(ledger)

    assert view.state == "ok"
    assert len(view.candidates) == 1
    row = view.candidates[0]
    assert (row.artifact_id, row.version) == ("meeting-audio-42", "v1")
    assert row.artifact_class == AUDIO_CLASS
    assert row.band == "low"
    assert row.confidence == pytest.approx(0.9)
    assert row.rationale == RATIONALE
    assert row.evidence_ids == ("ev-transcript", "ev-access")

    # The runtime route serves the same rows from the configured ledger.
    monkeypatch.setenv(RETENTION_LEDGER_PATH_ENV, str(ledger.path))
    real_ledger = meeting_retention_ledger
    monkeypatch.setattr(
        "app.retention.candidates_view.meeting_retention_ledger",
        lambda path: real_ledger(path, clock=lambda: T0 + timedelta(hours=1)),
    )
    payload = companion_routes.read_companion_retention_candidates()
    assert payload["state"] == "ok"
    assert [item["rationale"] for item in payload["candidates"]] == [RATIONALE]
    assert payload["candidates"][0]["artifact_class"] == AUDIO_CLASS
    assert payload["candidates"][0]["band"] == "low"

    # The shell hosts the list as a table with class, band, confidence and rationale columns.
    html = _shell_html()
    card = _card(html)
    for column in ("artifact_class", "band", "confidence", "rationale"):
        assert f'data-column="{column}"' in card
    controller = _controller(html)
    for column in ("artifact_class", "band", "confidence", "rationale", "evidence_ids"):
        assert f"cell('{column}'" in controller
    assert handler_allows_get()


def handler_allows_get() -> bool:
    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    return handler_cls.route_allowed("GET", RETENTION_CANDIDATES_ENDPOINT)


def test_view_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    html = _shell_html()
    card = _card(html)
    controller = _controller(html)

    # The only control in the card is the opener; no action buttons, forms or inputs.
    assert card.count("<button") == 1
    assert 'data-testid="retention-candidates-open"' in card
    assert "<form" not in card and "<input" not in card
    assert 'data-read-only="true"' in card
    # The controller only reads: one GET, no other verb, and it creates no buttons.
    assert re.findall(r"method: '([A-Z]+)'", controller) == ["GET"]
    assert "createElement('button')" not in controller
    for label in ("Keep", "Hold", "Delete", "Reclaim", "Archive"):
        assert label not in card
        assert label not in controller

    # The page proxy admits only the GET read.
    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    assert handler_cls.route_allowed("GET", RETENTION_CANDIDATES_ENDPOINT)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert not handler_cls.route_allowed(method, RETENTION_CANDIDATES_ENDPOINT)

    # The runtime exposes the list as a GET route only.
    methods = {
        method
        for route in companion_routes.router.routes
        if isinstance(route, APIRoute) and route.path.endswith("/retention-candidates")
        for method in route.methods
    }
    assert methods == {"GET"}

    # Unconfigured is reported as such, not as an empty list; the view is always read-only.
    monkeypatch.delenv(RETENTION_LEDGER_PATH_ENV, raising=False)
    monkeypatch.delenv("INSTANCE_VAULT_REGISTRY_PATH", raising=False)
    payload = companion_routes.read_companion_retention_candidates()
    assert payload == {
        "state": "not_configured",
        "read_only": True,
        "candidates": [],
        "unassessed": 0,
        "evaluated_at": None,
    }
    assert build_retention_candidates_view(None).read_only is True


def test_held_and_stale_not_listed(ledger: RetentionLedger, clock: _Clock) -> None:
    max_age = timedelta(days=load_policy_profile().assessment.max_age_days)
    ledger.record_assessment(_assess("fresh-audio"), artifact_class=AUDIO_CLASS)
    ledger.record_assessment(_assess("held-audio"), artifact_class=AUDIO_CLASS)
    ledger.place_hold("held-audio", actor="vault-owner")
    ledger.record_assessment(
        _assess("stale-audio", at=T0 - max_age - timedelta(days=1)), artifact_class=AUDIO_CLASS
    )

    listed = {row.artifact_id for row in build_retention_candidates_view(ledger).candidates}

    assert listed == {"fresh-audio"}

    # Once the fresh assessment ages past the profile limit it leaves the list too.
    clock.now = T0 + max_age + timedelta(days=1)
    assert build_retention_candidates_view(ledger).candidates == ()


def test_evidence_ids_from_status_snapshot(
    ledger: RetentionLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger.record_assessment(_assess("meeting-audio-42"), artifact_class=AUDIO_CLASS)
    unavailable = assess_artifact(
        AssessmentRequest(
            artifact_ref={"artifact_id": "unassessed", "version": "v1"},
            artifact_class=AUDIO_CLASS,
            evidence_bundle=(
                EvidenceItem(
                    evidence_id="e", signal="uniqueness_and_recoverability", value="unique"
                ),
            ),
            profile_version=1,
            trace_id="trace-2",
        ),
        local_model=LocalModelBinding(client=_FakeLocalModel({}), model="m"),
        clock=lambda: T0,
    )
    assert unavailable.outcome == "unavailable"
    ledger.record_assessment(unavailable, artifact_class=AUDIO_CLASS)

    # A single ledger read supplies both the status and its evidence ids.
    snapshot = ledger.entries()
    reads: list[int] = []

    def read_once() -> list[Any]:
        reads.append(1)
        return snapshot

    monkeypatch.setattr(ledger, "entries", read_once)
    view = build_retention_candidates_view(ledger)

    assert len(reads) == 1
    assert [row.evidence_ids for row in view.candidates] == [("ev-transcript", "ev-access")]
    assert view.unassessed == 1
    assert "payload.unassessed" in _controller(_shell_html())
