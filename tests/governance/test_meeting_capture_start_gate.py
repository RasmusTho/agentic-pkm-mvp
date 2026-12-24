"""Meeting capture start gate and its production start command (#6702)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.governance import meeting_capture_gate as gate
from app.governance.meeting_capture_gate import (
    NOTICE_TEXT,
    CaptureStartRequest,
    evaluate_capture_start,
    notice_sha256,
)
from app.heimdal import desktop_capture_start, meeting_ledger
from app.heimdal.desktop_capture_start import CaptureStartRefused, start_desktop_meeting_capture
from app.receipts import meeting_consent_receipts
from app.receipts.meeting_consent_receipts import get_meeting_consent_receipt, meeting_consent_dir
from app.write_guard import WritesBlockedError

DEVICE = "desk-1"


@pytest.fixture(autouse=True)
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("HEIMDAL_MEETING_LEDGER_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setattr(
        meeting_consent_receipts.DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "ok"}
    )
    vault = tmp_path / "vault"
    vault.mkdir()
    return vault


def _request(**overrides) -> CaptureStartRequest:
    values = {
        "session_id": str(uuid4()),
        "device_id": DEVICE,
        "explicit_user_start": True,
        "notice_language": "sv",
        "acknowledged_notice_sha256": notice_sha256("sv"),
    }
    values.update(overrides)
    return CaptureStartRequest(**values)


def test_notice_text_is_the_owner_approved_d3_text() -> None:
    assert NOTICE_TEXT["sv"] == (
        "Det här mötet spelas in och transkriberas lokalt på min dator för att skapa anteckningar. "
        "Inget skickas till externa tjänster. Jag ansvarar för att deltagarna har informerats."
    )
    assert NOTICE_TEXT["en"] == (
        "This meeting is recorded and transcribed locally on my computer to create notes. "
        "Nothing is sent to external services. I am responsible for having informed the participants."
    )
    # v1 is local-only (D2): no remote provider is configured by default.
    assert gate.configured_remote_providers() == ()


def test_start_refused_without_notice(runtime: Path) -> None:
    for request, reason in (
        (_request(acknowledged_notice_sha256=None), "notice_not_acknowledged"),
        (_request(acknowledged_notice_sha256=notice_sha256("en")), "notice_acknowledgement_mismatch"),
        (_request(acknowledged_notice_sha256="0" * 64), "notice_acknowledgement_mismatch"),
        (_request(explicit_user_start=False), "explicit_user_start_missing"),
    ):
        with pytest.raises(CaptureStartRefused) as refused:
            start_desktop_meeting_capture(request, vault_root=runtime)
        assert reason in refused.value.decision.refusals
        # Refusal happens before anything is written or opened.
        assert meeting_ledger.get_meeting_session(request.session_id) is None
        assert get_meeting_consent_receipt(request.session_id, runtime) is None


def test_remote_provider_requires_disclosure(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    decision = evaluate_capture_start(_request(), remote_providers=("remote-asr",))
    assert decision.allowed is False
    assert decision.refusals == ("provider_disclosure_missing:remote-asr",)
    acknowledged = evaluate_capture_start(
        _request(acknowledged_provider_disclosures=frozenset({"remote-asr"})), remote_providers=("remote-asr",)
    )
    assert acknowledged.allowed is True

    # Through the start command: a configured provider blocks start until disclosed.
    monkeypatch.setattr(desktop_capture_start, "configured_remote_providers", lambda: ("remote-asr",))
    request = _request()
    with pytest.raises(CaptureStartRefused):
        start_desktop_meeting_capture(request, vault_root=runtime)
    assert meeting_ledger.get_meeting_session(request.session_id) is None

    disclosed = _request(acknowledged_provider_disclosures=frozenset({"remote-asr"}))
    result = start_desktop_meeting_capture(disclosed, vault_root=runtime)
    assert result.receipt["remote_providers"] == ["remote-asr"]
    assert result.receipt["acknowledged_provider_disclosures"] == ["remote-asr"]


def test_gate_invoked_from_start_command(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[CaptureStartRequest] = []
    real = desktop_capture_start.evaluate_capture_start

    def spy(request, **kwargs):
        calls.append(request)
        return real(request, **kwargs)

    monkeypatch.setattr(desktop_capture_start, "evaluate_capture_start", spy)
    request = _request()
    result = start_desktop_meeting_capture(request, vault_root=runtime)

    assert calls == [request]
    assert result.session_created is True
    assert result.session.ingress_source == meeting_ledger.SOURCE_DESKTOP
    assert meeting_ledger.get_meeting_session(request.session_id) is not None
    # The start command is the production seam and binds the real gate function.
    assert real is gate.evaluate_capture_start


def test_ack_receipt_persisted(runtime: Path) -> None:
    request = _request(notice_language="en", acknowledged_notice_sha256=notice_sha256("en"))
    result = start_desktop_meeting_capture(request, vault_root=runtime)
    assert result.receipt_created is True

    stored = get_meeting_consent_receipt(request.session_id, runtime)
    assert stored is not None
    assert stored["session_id"] == result.session.session_id
    assert stored["device_id"] == DEVICE
    assert stored["notice_language"] == "en"
    assert stored["notice_sha256"] == notice_sha256("en")
    assert stored["notice_version"] == gate.NOTICE_VERSION
    # Durable on disk in the vault, one JSON line per session.
    lines = [
        json.loads(line)
        for shard in meeting_consent_dir(runtime).glob("*.jsonl")
        for line in shard.read_text(encoding="utf-8").splitlines()
    ]
    assert [line["session_id"] for line in lines] == [request.session_id]

    # A replayed start returns the stored receipt and session, never a second row.
    replay = start_desktop_meeting_capture(request, vault_root=runtime)
    assert (replay.receipt_created, replay.session_created) == (False, False)
    assert replay.receipt == stored
    assert len(list(meeting_consent_receipts.iter_meeting_consent_receipts(runtime))) == 1


def test_blocked_write_guard_prevents_start(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        meeting_consent_receipts.DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "safe_mode", "reason": "test"}
    )
    request = _request()
    with pytest.raises(WritesBlockedError):
        start_desktop_meeting_capture(request, vault_root=runtime)
    # No receipt means no session: capture cannot start without the durable acknowledgement.
    assert meeting_ledger.get_meeting_session(request.session_id) is None


def test_ack_receipt_is_fsynced_before_start(runtime: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """KD-A5D9D8C34864: the receipt line and a new shard's directory entry are fsynced."""
    synced: list[int] = []
    real_fsync = meeting_consent_receipts.os.fsync

    def spy(descriptor: int) -> None:
        synced.append(descriptor)
        real_fsync(descriptor)

    monkeypatch.setattr(meeting_consent_receipts.os, "fsync", spy)
    start_desktop_meeting_capture(_request(), vault_root=runtime)
    assert len(synced) == 2  # the shard line, then the directory entry of the new shard
    start_desktop_meeting_capture(_request(), vault_root=runtime)
    assert len(synced) == 3  # an existing shard needs only the line fsync


def test_conflicting_receipt_replay_is_refused(runtime: Path) -> None:
    """KD-27766AC8F74F: a replay from another device never reuses the stored receipt."""
    request = _request()
    receipt = meeting_consent_receipts.MeetingConsentReceipt(
        session_id=request.session_id,
        device_id=DEVICE,
        notice_version=gate.NOTICE_VERSION,
        notice_language="sv",
        notice_sha256=notice_sha256("sv"),
        acknowledged_at=meeting_consent_receipts.utcnow(),
    )
    meeting_consent_receipts.append_meeting_consent_receipt(receipt, vault_root=runtime)
    other = _request(session_id=request.session_id, device_id="desk-2")
    with pytest.raises(meeting_consent_receipts.MeetingConsentReceiptConflictError):
        start_desktop_meeting_capture(other, vault_root=runtime)
    assert meeting_ledger.get_meeting_session(request.session_id) is None
    # The matching replay still succeeds and opens the session once.
    result = start_desktop_meeting_capture(request, vault_root=runtime)
    assert result.receipt_created is False and result.session_created is True
