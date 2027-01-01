"""The desktop meeting session runner over the real slice seams (issue #6768).

Admission, ledger, projection, finalization, bundle assembly and the sidecar board all run for
real. Only the two external engines are stubbed at their existing seams: ASR
(``app.media.transcribe.run_asr``, the one-Whisper seam) and the hybrid index search under
``retrieve``.
"""

from __future__ import annotations

import wave
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import app.retrieval.capability as capability
from app.api.routes import active_context_selection as selections
from app.governance.governed_write import GovernedWriteAdapter
from app.heimdal import media_receipts, meeting_finalization, meeting_ledger, raw_store
from app.heimdal.consent_ledger import reset_memory_consent_ledger
from app.heimdal.desktop_audio_capture import (
    SAMPLE_RATE_HZ,
    CapturedAudio,
    CaptureState,
    CaptureStateChange,
)
from app.instance.active_context_service import (
    ACTION_SELECTION_INSPECT,
    PERMISSION_SELECTION_READ,
    WRITE_CLASS_READ,
)
from app.instance.context_bound_write import context_bound_write_window
from app.media import transcribe
from app.meeting_context.desktop_session import DesktopMeetingSession, MeetingMetadata
from app.meeting_context.note_proposal import draft_meeting_note
from app.meeting_context.sidecar_cards import (
    SIDECAR_BOARD,
    SidecarCard,
    SourceLink,
    read_sidecar_view,
)
from app.observability.meeting_quality import MeetingQualityRecorder
from app.retrieval.hybrid import ScopedRetrieval
from app.write_guard import DEFAULT_WRITE_GUARD
from tests.api.test_multi_vault_governed_writes import setup_capture

pytestmark = pytest.mark.not_pg

DEVICE = "local-desktop"
SEGMENT_SECONDS = 0.5
SEGMENT_BYTES = int(SEGMENT_SECONDS * SAMPLE_RATE_HZ) * 2
NOTES = {
    "orion": {
        "id": "art-orion",
        "doc_id": "doc-orion",
        "text": "Orion: the vendor slipped, so the launch is planned for March.",
        "score": 0.9,
        "source_ref": "Projects/Orion/Weekly 2026-12-01.md",
        "payload": {"title": "Orion weekly"},
    },
    "budget": {
        "id": "art-budget",
        "doc_id": "doc-budget",
        "text": "Budget review: travel is frozen until Q2.",
        "score": 0.86,
        "source_ref": "Finance/Budget 2027.md",
        "payload": {"title": "Budget 2027"},
    },
}


def _speech(text: str) -> bytes:
    """Fixture audio: one segment of PCM that carries its spoken text for the ASR stub."""
    raw = text.encode("utf-8")
    raw += b"\0" * (len(raw) % 2)
    assert len(raw) < SEGMENT_BYTES
    return raw + b"\0" * (SEGMENT_BYTES - len(raw))


def _fixture_asr(path_wav: Path, **_: Any) -> dict[str, Any]:
    with wave.open(str(path_wav), "rb") as handle:
        text = handle.readframes(handle.getnframes()).rstrip(b"\0").decode("utf-8")
    if text.startswith("FAIL"):
        raise RuntimeError("fixture ASR failure")
    return {
        "text": text,
        "segments": [{"start": 0.0, "end": SEGMENT_SECONDS, "text": text}],
        "language": "en",
    }


def _search(query: str, **_: Any) -> ScopedRetrieval:
    lowered = query.casefold()
    hits = [dict(note) for key, note in NOTES.items() if key in lowered]
    return ScopedRetrieval(results=hits)


@pytest.fixture(autouse=True)
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("HEIMDAL_RAW_STORE_KEY", "9f" * 32)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    for store in ("LEDGER", "PROJECTION", "BLOCKS", "FINALIZATION"):
        monkeypatch.setenv(f"HEIMDAL_MEETING_{store}_PATH", str(tmp_path / f"{store}.sqlite3"))
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("HEIMDAL_MEETING_VAULT_ROOT", str(vault))
    monkeypatch.setattr(transcribe, "run_asr", _fixture_asr)
    monkeypatch.setattr(capability, "scoped_hybrid_search", _search)
    raw_store.reset_memory_raw_store()
    media_receipts.reset_memory_media_receipts()
    reset_memory_consent_ledger()
    SIDECAR_BOARD.clear()
    yield vault
    SIDECAR_BOARD.clear()


def _session(**overrides: Any) -> DesktopMeetingSession:
    session_id = str(uuid4())
    meeting_ledger.open_meeting_session(
        session_id=session_id, device_id=DEVICE, ingress_source=meeting_ledger.SOURCE_DESKTOP
    )
    args: dict[str, Any] = {
        "session_id": session_id,
        "device_id": DEVICE,
        "metadata": MeetingMetadata(title="Weekly sync"),
        "segment_seconds": SEGMENT_SECONDS,
    }
    return DesktopMeetingSession(**(args | overrides))


def _say(session: DesktopMeetingSession, *texts: str) -> None:
    for offset, text in enumerate(texts):
        session(
            CapturedAudio(
                session_id=session.session_id, offset_s=offset * SEGMENT_SECONDS, pcm=_speech(text)
            )
        )


def _change(session: DesktopMeetingSession, state: CaptureState) -> CaptureStateChange:
    return CaptureStateChange(
        session_id=session.session_id,
        previous=CaptureState.RECORDING,
        current=state,
        reason="test",
        at=datetime.now(timezone.utc),
        input_source="fixture",
    )


@pytest.fixture
def transcript_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime, registration, _, _, headers = setup_capture(tmp_path, monkeypatch)
    root = Path(registration.path).resolve()
    binding_id = registration.vault_binding_id
    monkeypatch.setenv("HEIMDAL_MEETING_VAULT_ROOT", str(root))
    service = selections.build_selection_service(selections.get_selection_store())
    context = service.resolve_request_context(
        derived=service.derive("trusted_loopback"),
        session_bearer=headers["X-Active-Context-Session"],
        override_bearer=None,
        action=ACTION_SELECTION_INSPECT,
        write_class=WRITE_CLASS_READ,
        required_permission=PERMISSION_SELECTION_READ,
    ).snapshot

    @contextmanager
    def authorize(resource: str):
        gov = GovernedWriteAdapter()
        fields = {
            "action": meeting_finalization.FINALIZATION_WRITE_ACTION,
            "write_class": meeting_finalization.FINALIZATION_WRITE_CLASS,
            "actor": "desktop-meeting-host",
            "resource": resource,
        }
        grant = gov.issue_decision_token(write_guard=DEFAULT_WRITE_GUARD, **fields)
        grant = gov.bind_context(grant, context=context, target_binding_id=binding_id)
        with context_bound_write_window(
            context,
            target_binding_id=binding_id,
            token=grant.decision_token,
            registry_store=runtime.registry,
            **fields,
        ):
            yield

    return root, binding_id, authorize


def test_audio_admitted_as_desktop_segments() -> None:
    with pytest.raises(ValueError):
        DesktopMeetingSession(session_id="x", device_id=DEVICE, segment_seconds=20)
    session = _session()
    _say(session, "Hello everyone.", "Let us start.")
    # A partial segment waits in the buffer until a pause flushes it.
    session(
        CapturedAudio(
            session_id=session.session_id,
            offset_s=1.0,
            pcm=_speech("Short one.")[: SEGMENT_BYTES // 2],
        )
    )
    assert session.admitted_segments == 2
    session.on_capture_state(_change(session, CaptureState.PAUSED))
    assert session.admitted_segments == 3

    report = meeting_ledger.build_gap_report(session.session_id)
    assert report["received"] == [0, 1, 2]
    receipts = media_receipts.all_media_receipts()
    assert {receipt.payload["ingress_source"] for receipt in receipts} == {
        meeting_ledger.SOURCE_DESKTOP
    }
    from app.heimdal import meeting_projection

    rows = meeting_projection.build_projection(session.session_id)["transcript"]
    assert [(row["seq"], row["kind"], row["text"]) for row in rows] == [
        (0, "segment", "Hello everyone."),
        (1, "segment", "Let us start."),
        (2, "segment", "Short one."),
    ]
    # Audio from another session is refused rather than admitted here.
    with pytest.raises(Exception, match="another session"):
        session(CapturedAudio(session_id="other", offset_s=0.0, pcm=b"\0\0"))


def test_turns_refresh_cards() -> None:
    quality = MeetingQualityRecorder()
    clock = [datetime.now(timezone.utc) - timedelta(minutes=10)]
    session = _session(quality=quality, clock=lambda: clock[0])
    _say(session, "Where are we on the Orion launch?")
    for host in ("companion_shell", "chat"):
        view = read_sidecar_view(session.session_id, host=host, now=clock[0])  # type: ignore[arg-type]
        assert [(card.headline, card.state) for card in view.cards] == [("Orion weekly", "live")]
        assert view.cards[0].sources[0].ref == "Projects/Orion/Weekly 2026-12-01.md"

    # The discussion moves on past the turn window: the budget card is live and the Orion card,
    # no longer selected, is marked as moved on and withheld 60 s later (D4).
    clock[0] += timedelta(seconds=130)
    _say(session, "Next item is the budget.")
    cards = {card.headline: card for card in SIDECAR_BOARD.cards_for(session.session_id)}
    assert cards["Orion weekly"].topic_moved_on_at == clock[0]
    assert cards["Budget 2027"].topic_moved_on_at is None
    assert cards["Budget 2027"].segment_seqs == (1,)
    later = clock[0] + timedelta(seconds=61)
    view = read_sidecar_view(session.session_id, host="chat", now=later)
    assert {item.card_id: item.reason for item in view.withheld}[
        cards["Orion weekly"].card_id
    ] == "topic_moved_on"
    observations = quality.snapshot()["observations"]
    assert observations["card_latency"] == 2 and observations["context_refresh_interval"] == 1


def test_gap_withholds_cards() -> None:
    session = _session()
    _say(session, "Orion first.", "FAIL Orion again.")
    assert session.admitted_segments == 2
    cards = SIDECAR_BOARD.cards_for(session.session_id)
    # The failed segment produced no turn, so no card rests on it.
    assert cards and all(card.segment_seqs == (0,) for card in cards)

    # A card on a segment that was never admitted is withheld as a capture gap on both hosts.
    now = datetime.now(timezone.utc)
    SIDECAR_BOARD.publish(
        SidecarCard(
            card_id="on-gap",
            meeting_id=session.session_id,
            headline="Orion",
            kind="source",
            sources=(SourceLink(label="Orion", ref="Projects/Orion/Weekly 2026-12-01.md"),),
            confidence=0.95,
            relevance=0.95,
            utterance_ended_at=now,
            available_at=now,
            segment_seqs=(7,),
        )
    )
    for host in ("companion_shell", "chat"):
        view = read_sidecar_view(session.session_id, host=host)  # type: ignore[arg-type]
        assert {item.card_id: item.reason for item in view.withheld}["on-gap"] == "capture_gap"


def test_stop_finalizes_and_drafts(transcript_authority) -> None:
    root, binding_id, authorize = transcript_authority
    session = _session()
    _say(session, "Welcome to the Orion sync.", "We agreed to move the Orion launch to March.")
    session(
        CapturedAudio(
            session_id=session.session_id,
            offset_s=1.0,
            pcm=_speech("Who owns the vendor follow-up?"),
        )
    )
    assert session.close() == 3
    with pytest.raises(Exception, match="closed"):
        _say(session, "too late")

    finalized = session.finalize(vault_root=root, vault_binding_id=binding_id, authorize=authorize)
    assert finalized["status"] == "finalized"
    assert finalized["receipt"]["completeness"] == "complete"
    transcript = root / finalized["receipt"]["artifact_refs"]["transcript"]
    assert "We agreed to move the Orion launch to March." in transcript.read_text(encoding="utf-8")

    draft = draft_meeting_note(session.session_id, vault_root=root)
    assert [(item.section, item.first_seq) for item in draft.items] == [
        ("decision", 1),
        ("open_question", 2),
    ]


def test_desktop_derivation_seam_refuses_foreign_segments() -> None:
    from app.heimdal import meeting_projection

    session = _session()
    _say(session, "Hello.")
    sha = meeting_ledger.build_gap_report(session.session_id)["segments"][0]["content_sha256"]
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="admitted segment"):
        meeting_projection.record_desktop_derivation(
            session_id=session.session_id, session_seq=0, content_sha256="0" * 64, text="forged"
        )
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="admitted segment"):
        meeting_projection.record_desktop_derivation(
            session_id=session.session_id, session_seq=5, content_sha256=sha, text="forged"
        )
    cross_device = str(uuid4())
    meeting_ledger.open_meeting_session(session_id=cross_device, device_id=DEVICE)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="desktop session"):
        meeting_projection.record_desktop_derivation(
            session_id=cross_device, session_seq=0, content_sha256=sha, text="forged"
        )
    # The recorded derivation stays the first one; a replay does not overwrite it.
    again = meeting_projection.record_desktop_derivation(
        session_id=session.session_id, session_seq=0, content_sha256=sha, text="overwrite"
    )
    assert again.text == "Hello."


def test_slow_asr_card_is_late_and_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    quality = MeetingQualityRecorder()
    clock = [datetime.now(timezone.utc) - timedelta(minutes=5)]

    def slow_asr(path_wav: Path, **kwargs: Any) -> dict[str, Any]:
        clock[0] += timedelta(seconds=25)  # local ASR takes longer than the 20 s card budget
        return _fixture_asr(path_wav, **kwargs)

    # The local engine binds the ASR seam when the session is built.
    monkeypatch.setattr(transcribe, "run_asr", slow_asr)
    session = _session(quality=quality, clock=lambda: clock[0])
    _say(session, "Orion status?", "Orion again?")
    card = SIDECAR_BOARD.cards_for(session.session_id)[0]
    assert (card.available_at - card.utterance_ended_at).total_seconds() >= 25
    view = read_sidecar_view(session.session_id, host="chat", now=clock[0])
    assert "late_card" in view.cards[0].stale_reasons
    snapshot = quality.snapshot()
    # Reselecting the Orion card on the second turn is not a second delivery.
    assert snapshot["observations"]["card_latency"] == 1
    assert snapshot["limit_misses"]["card_latency"] == 1


class _Outage:
    """Storing audio fails while ``error`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.heimdal import media_ingress

        self.error: Exception | None = None
        self._real = media_ingress.admit_media_bytes
        monkeypatch.setattr(media_ingress, "admit_media_bytes", self._admit)

    def _admit(self, *args: Any, **kwargs: Any) -> Any:
        if self.error is not None:
            raise self.error
        return self._real(*args, **kwargs)


def _rows(session: DesktopMeetingSession) -> list[tuple[int, str, str]]:
    from app.heimdal import meeting_projection

    rows = meeting_projection.build_projection(session.session_id)["transcript"]
    return [(row["seq"], row["kind"], row["text"]) for row in rows]


def test_failed_admission_is_stored_later(
    monkeypatch: pytest.MonkeyPatch, transcript_authority
) -> None:
    root, binding_id, authorize = transcript_authority
    outage = _Outage(monkeypatch)
    session = _session()
    _say(session, "Part 0.")
    outage.error = RuntimeError("the database is restarting")
    lost_for_now = [f"Part {n}." for n in range(1, 6)] + ["Orion came up."]
    _say(session, *lost_for_now)  # the capture goes on
    assert (session.admitted_segments, session.waiting_segments) == (1, 6)

    # Once audio is stored again a few waiting segments follow each live one.
    outage.error = None
    _say(session, "Part 7.")
    assert (session.admitted_segments, session.waiting_segments) == (5, 3)
    # The rest is stored when the meeting stops, each in its own place.
    assert session.close() == 8
    assert (session.waiting_segments, session.lost_segments) == (0, 0)
    assert _rows(session) == [
        (seq, "segment", text)
        for seq, text in enumerate(["Part 0.", *lost_for_now, "Part 7."])
    ]
    assert SIDECAR_BOARD.cards_for(session.session_id) == ()  # late audio makes no live card
    finalized = session.finalize(vault_root=root, vault_binding_id=binding_id, authorize=authorize)
    assert finalized["receipt"]["completeness"] == "complete"


def test_refused_audio_is_never_stored_later(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.heimdal.consent_ledger import ConsentRefusedError
    from app.heimdal.media_ingress import MediaAdmissionError

    outage = _Outage(monkeypatch)
    session = _session()
    outage.error = RuntimeError("the database is restarting")
    _say(session, "Waiting.")
    assert session.waiting_segments == 1

    # Consent is withdrawn; the raw store reports it as the cause of a failed write.
    outage.error = MediaAdmissionError("refused")
    outage.error.__cause__ = ConsentRefusedError("no active grant")
    with pytest.raises(MediaAdmissionError):
        _say(session, "Refused.")
    assert (session.waiting_segments, session.lost_segments) == (0, 2)

    outage.error = None
    _say(session, "Allowed again.")
    assert session.close() == 3
    assert meeting_ledger.build_gap_report(session.session_id)["received"] == [2]


def test_consent_withdrawn_during_recovery_drops_all_waiting_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review P1: a refusal met while catching up covers the whole backlog."""
    from app.heimdal.consent_ledger import ConsentRefusedError
    from app.heimdal.media_ingress import MediaAdmissionError

    outage = _Outage(monkeypatch)
    session = _session()
    outage.error = RuntimeError("the database is restarting")
    _say(session, *(f"Waiting {n}." for n in range(5)))
    assert session.waiting_segments == 5

    # The live segment is stored; consent is withdrawn while it is being transcribed.
    outage.error = None
    refused = MediaAdmissionError("refused")
    refused.__cause__ = ConsentRefusedError("no active grant")
    real_derive = session._derive

    def derive_then_withdraw(seq: int, media: bytes) -> None:
        real_derive(seq, media)
        outage.error = refused

    monkeypatch.setattr(session, "_derive", derive_then_withdraw)
    _say(session, "Live.")
    assert (session.waiting_segments, session.lost_segments) == (0, 5)

    outage.error = None  # given again: nothing from before may be stored now
    assert session.close() == 6
    assert meeting_ledger.build_gap_report(session.session_id)["received"] == [5]


def test_waiting_audio_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.meeting_context import desktop_session

    monkeypatch.setattr(desktop_session, "MAX_WAITING_AUDIO_BYTES", 2 * (SEGMENT_BYTES + 100))
    outage = _Outage(monkeypatch)
    session = _session()
    outage.error = RuntimeError("the database is down")
    _say(session, "One.", "Two.")
    with pytest.raises(RuntimeError, match="database is down"):
        _say(session, "Three.")
    assert (session.waiting_segments, session.lost_segments) == (2, 1)
    outage.error = None
    assert session.close() == 3
    assert meeting_ledger.build_gap_report(session.session_id)["received"] == [0, 1]


def test_failed_admission_leaves_a_gap(
    monkeypatch: pytest.MonkeyPatch, transcript_authority
) -> None:
    root, binding_id, authorize = transcript_authority
    from app.heimdal import media_ingress

    real_admit = media_ingress.admit_media_bytes

    def flaky_admit(*args: Any, **kwargs: Any) -> Any:
        if b"Lost part." in args[0]:
            raise media_ingress.MediaAdmissionError("ledger write failed")
        return real_admit(*args, **kwargs)

    monkeypatch.setattr(media_ingress, "admit_media_bytes", flaky_admit)
    session = _session()
    _say(session, "First part.")
    _say(session, "Lost part.", "Third part.")
    assert (session.admitted_segments, session.waiting_segments) == (2, 1)
    # It could not be stored at close either, so closing records the lost slot.
    assert session.close() == 3
    assert (session.waiting_segments, session.lost_segments) == (0, 1)
    finalized = session.finalize(vault_root=root, vault_binding_id=binding_id, authorize=authorize)
    assert finalized["receipt"]["completeness"] == "needs_attention"
    assert finalized["receipt"]["missing_seqs"] == [1]


def test_slow_assembly_card_is_late() -> None:
    from app.meeting_context.context_bundle import assemble_meeting_bundle

    clock = [datetime.now(timezone.utc) - timedelta(minutes=5)]

    def slow_assemble(request: Any) -> Any:
        clock[0] += timedelta(seconds=25)  # retrieval takes longer than the 20 s card budget
        return assemble_meeting_bundle(request)

    session = _session(clock=lambda: clock[0], assemble=slow_assemble)
    _say(session, "Orion status?")
    card = SIDECAR_BOARD.cards_for(session.session_id)[0]
    assert (card.available_at - card.utterance_ended_at).total_seconds() >= 25
    view = read_sidecar_view(session.session_id, host="chat", now=clock[0])
    assert "late_card" in view.cards[0].stale_reasons


def test_derivation_timing_is_segment_relative() -> None:
    from app.heimdal import meeting_projection

    first = _session()
    _say(first, "Opening words.", "Same words again.")
    second = _session()
    _say(second, "Same words again.")
    timing = {
        (session.session_id, row["seq"]): row["timing"]
        for session in (first, second)
        for row in meeting_projection.build_projection(session.session_id)["transcript"]
    }
    # Identical audio shares one cached derivation, so its times must not depend on position.
    assert timing[(first.session_id, 1)] == timing[(second.session_id, 0)]
    assert timing[(first.session_id, 1)][0]["start"] == 0.0
