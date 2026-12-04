"""Desktop capture uses the real admission, ledger, erasure and finalization seams."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Event
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.routes import active_context_selection as selections
from app.governance.governed_write import GovernedWriteAdapter
from app.heimdal import meeting_finalization, meeting_ledger, meeting_projection
from app.heimdal import media_ingress, media_receipts, raw_liveness, raw_store
from app.heimdal.consent_ledger import reset_memory_consent_ledger
from app.instance.active_context_service import (
    ACTION_SELECTION_INSPECT,
    PERMISSION_SELECTION_READ,
    WRITE_CLASS_READ,
)
from app.instance.context_bound_write import ContextBoundSourceRefused, context_bound_write_window
from app.media import transcribe
from app.write_guard import DEFAULT_WRITE_GUARD
from tests.api.test_multi_vault_governed_writes import setup_capture

pytestmark = pytest.mark.not_pg
DEVICE = "local-desktop"
DESKTOP = meeting_ledger.SOURCE_DESKTOP


@pytest.fixture(autouse=True)
def desktop_runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if request.node.get_closest_marker("pg") is not None:
        monkeypatch.setenv("STORE_BACKEND", "pg")
    else:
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
    raw_store.reset_memory_raw_store()
    media_receipts.reset_memory_media_receipts()
    reset_memory_consent_ledger()


@pytest.fixture
def session_id() -> str:
    identity = str(uuid4())
    meeting_ledger.open_meeting_session(
        session_id=identity, device_id=DEVICE, ingress_source=DESKTOP
    )
    return identity


def _admit(
    session_id: str, seq: int, *, capture_id: str | None = None, audio: bytes | None = None, **overrides
):
    if audio is None:
        audio = f"synthetic audio segment {seq}".encode()
    if capture_id is None:
        if overrides.get("ingress_source", DESKTOP) == DESKTOP:
            capture_id = media_ingress.desktop_segment_capture_id(DEVICE, session_id, seq)
        else:
            capture_id = str(uuid4())
    args = {
        "capture_id": capture_id,
        "content_sha256": hashlib.sha256(audio).hexdigest(),
        "kind": "audio",
        "captured_at": "2026-12-03T08:30:00Z",
        "device_id": DEVICE,
        "schema_version": 1,
        "session_id": session_id,
        "session_seq": seq,
        "trace_id": "desktop-ledger-test",
        "ingress_source": DESKTOP,
        "desktop_duration_ms": 4000,
    }
    return media_ingress.admit_media_bytes(audio, **(args | overrides))


def _close(session_id: str, count: int):
    return meeting_ledger.close_meeting_session(
        session_id=session_id, final_seq_count=count, desktop_device_id=DEVICE
    )


@pytest.fixture
def transcript_authority(tmp_path, monkeypatch):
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
    def authorize(
        resource, *, action=meeting_finalization.FINALIZATION_WRITE_ACTION,
        write_class=meeting_finalization.FINALIZATION_WRITE_CLASS,
    ):
        gov = GovernedWriteAdapter()
        fields = {
            "action": action,
            "write_class": write_class,
            "actor": "desktop-meeting-test-controller",
            "resource": resource,
        }
        grant = gov.issue_decision_token(write_guard=DEFAULT_WRITE_GUARD, **fields)
        grant = gov.bind_context(grant, context=context, target_binding_id=binding_id)
        with context_bound_write_window(
            context, target_binding_id=binding_id, token=grant.decision_token,
            registry_store=runtime.registry, **fields,
        ):
            yield

    return root, binding_id, authorize


def test_desktop_segments_admitted_via_receipt_seam(session_id, monkeypatch):
    def unexpected_asr(**_kwargs):
        pytest.fail("Desktop ingress must not invoke the cross-device ASR path")

    monkeypatch.setattr(meeting_projection, "derive_segment", unexpected_asr)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="live admission seam"):
        meeting_ledger.record_segment_admission(
            session_id=session_id, session_seq=0, receipt_id="invented", content_sha256="0" * 64,
            ingress_source=DESKTOP, device_id=DEVICE,
        )
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="desktop admission"):
        _admit(session_id, 0, ingress_source=meeting_ledger.SOURCE_CROSS_DEVICE)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="20-second"):
        _admit(session_id, 0, desktop_duration_ms=20_000)
    assert media_receipts.all_media_receipts() == []
    assert raw_store.all_raw_records() == []

    admission = _admit(session_id, 0)
    assert admission.receipt == media_receipts.get_media_receipt_by_id(admission.receipt.receipt_id)
    assert admission.receipt.payload["ingress_source"] == DESKTOP
    report = meeting_ledger.build_gap_report(session_id)
    assert [row["receipt_id"] for row in report["segments"]] == [admission.receipt.receipt_id]
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="reserved"):
        _admit(
            session_id, 0, capture_id=admission.receipt.capture_id,
            ingress_source=meeting_ledger.SOURCE_CROSS_DEVICE, session_seq=None,
        )


def test_failed_admission_event_never_creates_segment(session_id, monkeypatch):
    monkeypatch.setattr(media_ingress, "_emit_admission_event", lambda *args, **kw: False)
    with pytest.raises(media_ingress.MediaAdmissionEventPersistenceError):
        _admit(session_id, 0)
    assert media_receipts.all_media_receipts() == []
    assert meeting_ledger.build_gap_report(session_id)["segments"] == []


@pytest.mark.parametrize(
    "_backend", [pytest.param("sqlite", id="sqlite"), pytest.param("pg", marks=pytest.mark.pg, id="postgres")]
)
def test_retry_heals_desktop_receipt_committed_before_ledger_write(session_id, monkeypatch, _backend):
    audio = f"unledgered synthetic segment {session_id}".encode()
    content_sha256 = hashlib.sha256(audio).hexdigest()
    capture_id = media_ingress.desktop_segment_capture_id(DEVICE, session_id, 0)

    def failed_ledger_write(**_kwargs):
        raise meeting_ledger.MeetingLedgerPersistenceError("interrupted ledger write")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(meeting_ledger, "record_segment_admission", failed_ledger_write)
        with pytest.raises(meeting_ledger.MeetingLedgerPersistenceError, match="interrupted"):
            _admit(session_id, 0, capture_id=capture_id, audio=audio)
    persisted = media_receipts.get_media_receipt(capture_id, content_sha256)
    assert persisted is not None
    assert media_ingress.receipt_answer(persisted, capture_id)["outcome"] == "admitted"
    assert meeting_ledger.build_gap_report(session_id)["segments"] == []
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="excludes"):
        _close(session_id, 0)
    assert _close(session_id, 1)[1]
    pending = meeting_ledger.build_gap_report(session_id)
    assert pending["missing"] == [0] and not pending["complete"]

    replay = _admit(session_id, 0, capture_id=capture_id, audio=audio)
    assert replay.idempotent_replay and replay.receipt == persisted
    repaired = meeting_ledger.build_gap_report(session_id)
    assert repaired["received"] == [0] and repaired["complete"]
    assert repaired["segments"][0]["late"]
    assert raw_store.get_raw_record_by_content_identity(content_sha256) is not None


def test_desktop_close_before_receipt_refuses_out_of_range_admission(session_id, monkeypatch, tmp_path):
    insert = raw_store.insert_raw_record

    def close_after_raw_write(**kwargs):
        record = insert(**kwargs)
        assert _close(session_id, 0)[1]
        return record

    monkeypatch.setattr(raw_store, "insert_raw_record", close_after_raw_write)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="outside"):
        _admit(session_id, 0)

    assert media_receipts.all_media_receipts() == []
    assert not (tmp_path / "outbox.jsonl").exists()
    assert meeting_ledger.build_gap_report(session_id)["received"] == []


def test_desktop_transfer_identity_is_bound_before_event_commit(session_id, tmp_path):
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="canonical"):
        _admit(f" {session_id} ", 0)
    capture_id = media_ingress.desktop_segment_capture_id(DEVICE, session_id, 0)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="canonical"):
        _admit(session_id, 1, capture_id=capture_id)
    assert media_receipts.all_media_receipts() == []
    assert raw_store.all_raw_records() == []
    admission = _admit(session_id, 0, capture_id=capture_id)
    event, = [
        json.loads(line) for line in (tmp_path / "outbox.jsonl").read_text().splitlines()
    ]
    assert event["payload"]["receipt_id"] == admission.receipt.receipt_id
    for field in ("device_id", "session_id", "session_seq", "ingress_source"):
        assert event["payload"][field] == admission.receipt.payload[field]


def test_legacy_http_reads_do_not_expose_desktop_receipts_or_sessions(session_id):
    receipt = _admit(session_id, 0).receipt
    with TestClient(app) as client:
        assert client.get(f"/api/heimdal/meeting/{session_id}/segments").status_code == 404
        assert client.get(f"/api/heimdal/meeting/{session_id}/projection").status_code == 404
        response = client.get("/api/heimdal/capture/receipts", params={"capture_id": receipt.capture_id})
    assert response.status_code == 200
    assert response.json()["receipts"][0]["outcome"] == "unknown"


def test_pause_resume_same_session_gap(session_id):
    _admit(session_id, 0)
    replay, created = meeting_ledger.open_meeting_session(
        session_id=session_id, device_id=DEVICE, ingress_source=DESKTOP
    )
    assert not created and replay.session_id == session_id
    _admit(session_id, 2)
    report = meeting_ledger.build_gap_report(session_id)
    assert report["received"] == [0, 2]
    assert report["missing"] == [1]
    assert not report["closed"]


def test_gap_recorded_on_drop(session_id):
    _admit(session_id, 0)
    _admit(session_id, 2)
    _close(session_id, 4)
    assert meeting_ledger.build_gap_report(session_id)["missing"] == [1, 3]
    late = _admit(session_id, 1)
    report = meeting_ledger.build_gap_report(session_id)
    assert report["closed"] and not report["complete"]
    assert report["missing"] == [3]
    assert any(row["late"] for row in report["segments"] if row["receipt_id"] == late.receipt.receipt_id)
    assert _admit(session_id, 1, capture_id=late.receipt.capture_id).idempotent_replay


def test_abandoned_session_close_rule(session_id):
    _admit(session_id, 2)
    for owner in (None, "other-desktop"):
        with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="owning desktop"):
            meeting_ledger.close_meeting_session(
                session_id=session_id, final_seq_count=4, desktop_device_id=owner
            )
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="excludes"):
        _close(session_id, 2)
    # Recovery declares the next sequence from the controller's last known
    # allocation, including slots already allocated but never transferred.
    closed, changed = _close(session_id, 4)
    assert changed and closed.closed and closed.final_seq_count == 4
    assert meeting_ledger.build_gap_report(session_id)["missing"] == [0, 1, 3]
    assert _close(session_id, 5) == (closed, False)
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="outside"):
        _admit(session_id, 4)
    replay, created = meeting_ledger.open_meeting_session(
        session_id=session_id, device_id=DEVICE, ingress_source=DESKTOP
    )
    assert not created and replay == closed


def test_retention_erasure_keeps_ledger_consistent(session_id):
    admission = _admit(session_id, 0)
    raw, = raw_store.all_raw_records()
    result = raw_liveness.governed_delete_raw_record(
        record_id=raw.id, reason="retention_window_expired", retention_window_days=30,
        deleted_at=datetime.now(timezone.utc) + timedelta(days=31),
    )
    assert result.outcome == "deleted"
    assert raw_store.all_raw_records() == []
    row, = meeting_ledger.build_gap_report(session_id)["segments"]
    assert row["receipt_id"] == admission.receipt.receipt_id
    assert not row["raw_ref"]
    assert media_ingress.receipt_answer(admission.receipt, admission.receipt.capture_id)["outcome"] == "erased"
    with pytest.raises(media_ingress.MediaEvidenceErasedError):
        _admit(session_id, 0, capture_id=admission.receipt.capture_id)
    assert meeting_ledger.build_gap_report(session_id)["segments"] == [row]


def test_erased_receipt_cannot_backfill_an_unwritten_desktop_slot(session_id, monkeypatch):
    with monkeypatch.context() as interrupted:
        def fail_write(**_kwargs):
            raise meeting_ledger.MeetingLedgerPersistenceError("interrupted ledger write")

        interrupted.setattr(meeting_ledger, "record_segment_admission", fail_write)
        with pytest.raises(meeting_ledger.MeetingLedgerPersistenceError):
            _admit(session_id, 0)
    receipt, = media_receipts.all_media_receipts()
    raw, = raw_store.all_raw_records()
    raw_liveness.governed_delete_raw_record(
        record_id=raw.id, reason="retention_window_expired", retention_window_days=30,
        deleted_at=datetime.now(timezone.utc) + timedelta(days=31),
    )
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="live admission seam"):
        meeting_ledger.record_segment_admission(
            session_id=session_id, session_seq=0, receipt_id=receipt.receipt_id,
            content_sha256=receipt.content_sha256, raw_ref=receipt.raw_ref,
            ingress_source=DESKTOP, device_id=DEVICE,
        )
    with pytest.raises(media_ingress.MediaEvidenceErasedError):
        _admit(session_id, 0)
    assert meeting_ledger.build_gap_report(session_id)["received"] == []


def test_transcript_links_audio_provenance(session_id, transcript_authority):
    root, binding_id, authorize = transcript_authority
    admission = _admit(session_id, 0)
    _close(session_id, 1)
    path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    args = {"vault_binding_id": binding_id, "desktop_device_id": DEVICE}
    with pytest.raises(ContextBoundSourceRefused, match="active governed"):
        meeting_finalization.finalize_session(session_id, **args)
    for different_grant in ({"action": "companion.capture.append"}, {"write_class": "vault_capture_append"}):
        with authorize(path, **different_grant):
            with pytest.raises(ContextBoundSourceRefused, match="action or class"):
                meeting_finalization.finalize_session(session_id, **args)
    assert not (root / path).exists()
    with authorize(path):
        finalized = meeting_finalization.finalize_session(session_id, **args)
    assert finalized["status"] == "finalized"
    assert finalized["receipt"]["completeness"] == "needs_attention"
    assert finalized["receipt"]["missing_seqs"] == [0]
    assert finalized["receipt"]["artifact_refs"] == {"transcript": path}
    transcript = root / path
    frontmatter = yaml.safe_load(transcript.read_text(encoding="utf-8").split("---", 2)[1])
    assert frontmatter["provenance"]["audio_sources"] == [{
        "sequence": 0,
        "admission_receipt_id": admission.receipt.receipt_id,
        "content_sha256": admission.receipt.content_sha256,
    }]
    assert media_receipts.get_media_receipt_by_id(
        frontmatter["provenance"]["audio_sources"][0]["admission_receipt_id"]
    ) == admission.receipt
    padded = f" {session_id} "
    assert meeting_finalization.prepare_desktop_finalization(
        padded, desktop_device_id=DEVICE, vault_root=root
    ) == path
    with authorize(path):
        assert meeting_finalization.finalize_session(padded, **args) == {
            "status": "replayed", "receipt": finalized["receipt"],
        }
    assert meeting_finalization.latest_receipt(padded, vault_binding_id=binding_id) == finalized["receipt"]


def test_desktop_transcript_paths_do_not_alias_opaque_sessions(transcript_authority):
    root, binding_id, authorize = transcript_authority
    first = "meeting/one"
    second = "sess-" + hashlib.sha256(first.encode()).hexdigest()[:16]
    paths = []
    for session_id in (first, second):
        meeting_ledger.open_meeting_session(
            session_id=session_id, device_id=DEVICE, ingress_source=DESKTOP
        )
        _close(session_id, 0)
        path = meeting_finalization.prepare_desktop_finalization(
            session_id, desktop_device_id=DEVICE, vault_root=root
        )
        with authorize(path):
            receipt = meeting_finalization.finalize_session(
                session_id, desktop_device_id=DEVICE, vault_binding_id=binding_id
            )["receipt"]
        assert receipt["session_id"] == session_id
        frontmatter = yaml.safe_load((root / path).read_text(encoding="utf-8").split("---", 2)[1])
        assert frontmatter["session_id"] == session_id
        paths.append(path)
    assert paths[0] != paths[1]


def test_desktop_finalization_refuses_an_unrelated_file_at_the_authorized_locator(
    session_id, transcript_authority
):
    root, binding_id, authorize = transcript_authority
    _admit(session_id, 0)
    _close(session_id, 1)
    path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    existing = root / path
    existing.parent.mkdir(parents=True)
    existing.write_text("unrelated human text", encoding="utf-8")
    with authorize(path):
        with pytest.raises(FileExistsError, match="authorized replay"):
            meeting_finalization.finalize_session(
                session_id, desktop_device_id=DEVICE, vault_binding_id=binding_id
            )
    assert existing.read_text(encoding="utf-8") == "unrelated human text"
    assert meeting_finalization.latest_receipt(session_id, vault_binding_id=binding_id) is None


def test_desktop_finalization_retries_an_identical_artifact_without_receipt(
    session_id, transcript_authority, monkeypatch
):
    root, binding_id, authorize = transcript_authority
    _admit(session_id, 0)
    _close(session_id, 1)
    path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    args = {"desktop_device_id": DEVICE, "vault_binding_id": binding_id}
    with monkeypatch.context() as interrupted:
        interrupted.setattr(meeting_finalization, "_emit_finalized_event", lambda *a, **k: False)
        with authorize(path):
            with pytest.raises(meeting_finalization.MeetingFinalizationError, match="event could not"):
                meeting_finalization.finalize_session(session_id, **args)
    before = (root / path).read_bytes()
    assert meeting_finalization.latest_receipt(session_id, vault_binding_id=binding_id) is None
    with authorize(path):
        assert meeting_finalization.finalize_session(session_id, **args)["status"] == "finalized"
    assert (root / path).read_bytes() == before


def test_desktop_replay_bytes_ignore_changed_asr_failure_diagnostics(
    session_id, transcript_authority, monkeypatch
):
    root, binding_id, authorize = transcript_authority
    cross_device = meeting_ledger.SOURCE_CROSS_DEVICE
    legacy_id = str(uuid4())
    meeting_ledger.open_meeting_session(session_id=legacy_id, device_id=DEVICE)
    diagnostic = "first provider diagnostic"

    def fail_asr(*_args, **_kwargs):
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(transcribe, "run_asr", fail_asr)
    _admit(session_id, 0)
    legacy = _admit(legacy_id, 0, ingress_source=cross_device)
    _close(session_id, 1)
    path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    args = {"desktop_device_id": DEVICE, "vault_binding_id": binding_id}
    with monkeypatch.context() as interrupted:
        interrupted.setattr(meeting_finalization, "_emit_finalized_event", lambda *a, **k: False)
        with authorize(path):
            with pytest.raises(meeting_finalization.MeetingFinalizationError, match="event could not"):
                meeting_finalization.finalize_session(session_id, **args)
    before = (root / path).read_bytes()
    assert b"transcript segment unavailable" in before
    assert diagnostic.encode() not in before

    diagnostic = "second provider diagnostic"
    _admit(legacy_id, 0, ingress_source=cross_device, capture_id=legacy.receipt.capture_id)
    row, = meeting_projection.build_projection(session_id)["transcript"]
    assert diagnostic in row["error"]
    with authorize(path):
        assert meeting_finalization.finalize_session(session_id, **args)["status"] == "finalized"
    assert (root / path).read_bytes() == before


def test_authorized_desktop_finalization_reconciles_late_audio(
    session_id, transcript_authority, monkeypatch
):
    root, binding_id, authorize = transcript_authority
    args = {"vault_binding_id": binding_id, "desktop_device_id": DEVICE}
    _admit(session_id, 0)
    _close(session_id, 2)
    before_path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    with authorize(before_path):
        first = meeting_finalization.finalize_session(session_id, **args)["receipt"]
    late = _admit(session_id, 1)
    assert meeting_finalization.latest_receipt(session_id, vault_binding_id=binding_id) == first
    after_path = meeting_finalization.prepare_desktop_finalization(
        session_id, desktop_device_id=DEVICE, vault_root=root
    )
    assert after_path != before_path
    with authorize(before_path):
        with pytest.raises(ContextBoundSourceRefused, match="locator changed"):
            meeting_finalization.finalize_session(session_id, **args)
    rolled_back_clock = datetime.fromisoformat(first["finalized_at"]) - timedelta(hours=1)
    monkeypatch.setattr(meeting_finalization, "_utcnow", lambda: rolled_back_clock)
    with authorize(after_path):
        meeting_finalization.maybe_refinalize(session_id, **args)
    current = meeting_finalization.latest_receipt(session_id, vault_binding_id=binding_id)
    assert current is not None
    assert current["supersedes"] == first["finalization_state"]
    assert current["finalized_at"] > first["finalized_at"]
    transcript = root / current["artifact_refs"]["transcript"]
    frontmatter = yaml.safe_load(transcript.read_text(encoding="utf-8").split("---", 2)[1])
    assert frontmatter["provenance"]["audio_sources"][1]["admission_receipt_id"] == late.receipt.receipt_id


def test_desktop_finalizations_cannot_publish_in_reverse_order(
    session_id, transcript_authority, monkeypatch
):
    root, binding_id, authorize = transcript_authority
    args = {"vault_binding_id": binding_id, "desktop_device_id": DEVICE}
    _admit(session_id, 0)
    _close(session_id, 2)

    def prepare():
        return meeting_finalization.prepare_desktop_finalization(
            session_id, desktop_device_id=DEVICE, vault_root=root
        )

    def commit(path):
        with authorize(path):
            return meeting_finalization.finalize_session(session_id, **args)["receipt"]

    older = prepare()
    entered, release = Event(), Event()
    create = meeting_finalization.create_candidate_note_once

    def pause(path, *args, **kwargs):
        if path == older:
            entered.set()
            assert release.wait(timeout=10)
        return create(path, *args, **kwargs)

    monkeypatch.setattr(meeting_finalization, "create_candidate_note_once", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(commit, older)
        try:
            assert entered.wait(timeout=10)
            _admit(session_id, 1)
            newer = prepare()
            assert newer != older
            with pytest.raises(meeting_finalization.MeetingFinalizationError, match="already in progress"):
                commit(newer)
            assert not (root / newer).exists()
        finally:
            release.set()
        first = in_flight.result(timeout=10)
    second = commit(newer)
    assert second["supersedes"] == first["finalization_state"]
    assert meeting_finalization.latest_receipt(session_id, vault_binding_id=binding_id) == second


def test_projection_not_canonical(session_id, tmp_path):
    _admit(session_id, 1)
    _close(session_id, 3)
    projection = meeting_projection.build_projection(session_id)
    assert projection["missing"] == [0, 2]
    assert [row["kind"] for row in projection["transcript"]] == ["gap", "pending", "gap"]
    assert not list((tmp_path / "vault").rglob("*.md"))
    with sqlite3.connect(tmp_path / "LEDGER.sqlite3") as conn:
        dump = "\n".join(conn.iterdump())
    assert "synthetic audio segment" not in dump
    assert "canonical" not in json.dumps(projection["transcript"])


def test_existing_sqlite_session_keeps_cross_device_ownership(tmp_path):
    session_id = str(uuid4())
    meeting_ledger.open_meeting_session(session_id=session_id, device_id="ipad-1")
    with sqlite3.connect(tmp_path / "LEDGER.sqlite3") as conn:
        conn.execute("DROP TRIGGER heimdal_meeting_source_guard")
        conn.execute("ALTER TABLE heimdal_meeting_session DROP COLUMN ingress_source")
    session = meeting_ledger.get_meeting_session(session_id)
    assert session is not None
    assert session.ingress_source == meeting_ledger.SOURCE_CROSS_DEVICE
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="already owned"):
        meeting_ledger.open_meeting_session(
            session_id=session_id, device_id=DEVICE, ingress_source=DESKTOP
        )
    assert meeting_ledger.close_meeting_session(session_id=session_id, final_seq_count=0)[1]
    with sqlite3.connect(tmp_path / "LEDGER.sqlite3") as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE heimdal_meeting_session SET ingress_source = 'desktop'")


def test_desktop_open_refuses_existing_orphan_segments():
    session_id = str(uuid4())
    _admit(session_id, 0, ingress_source=meeting_ledger.SOURCE_CROSS_DEVICE, kind="image")
    with pytest.raises(meeting_ledger.MeetingSessionAdmissionError, match="cross-device segments"):
        meeting_ledger.open_meeting_session(
            session_id=session_id, device_id=DEVICE, ingress_source=DESKTOP
        )
    assert meeting_ledger.get_meeting_session(session_id) is None
