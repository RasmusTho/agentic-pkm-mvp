"""Meeting session lifecycle + gap report HTTP surface (CDLM-02, issue #4385).

Three routes over `app.heimdal.meeting_ledger`, which owns every semantic:

- ``POST /api/heimdal/meeting/session`` — open a session, idempotent by the
  client-minted ``session_id``; a re-post replays the recorded outcome.
- ``POST /api/heimdal/meeting/{session_id}/close`` — record the declared final
  segment count; idempotent, and sessions never re-open.
- ``GET /api/heimdal/meeting/{session_id}/segments`` — the gap report:
  received sequence set, missing holes, close state, completeness, per-segment
  receipt refs, and needs-attention conflicts (INV-CDLM-9).

Posture matches the governed media ingress routes (same vertical, same
clients): LAN / loopback / tailnet peers only, refused with 403
`public_ingress_refused` otherwise — enforced by the same
`_assert_lan_posture` the capture routes use, so the two surfaces cannot
drift apart.

Named error states:

| Status | `error` | Meaning |
| --- | --- | --- |
| 403 | `public_ingress_refused` | Peer outside the LAN/loopback/tailnet posture |
| 404 | `meeting_session_unknown` | No ledger record for the named session |
| 422 | (FastAPI validation) | Malformed body/params |
| 500 | `meeting_ledger_failed` | Ledger write/read failed; nothing recorded |
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.api.compatibility_mutation import require_compatibility_write_root, seal_vault_mutation
from app.api.request_active_context import (
    current_scoped_route_read,
    resolve_optional_scoped_read_context,
    scoped_route_read,
)
from app.api.routes.heimdal_capture import _assert_lan_posture, _trace_id
from app.events.provenance import EventProvenance
from app.events.schema import make_outbox_event
from app.events.types import HEIMDAL_MEETING_USER_NOTE_WRITTEN
from app.outbox.events import INDEX_OUTBOX_PATH
from app.services import outbox as outbox_service
from app.heimdal import meeting_blocks, meeting_finalization, meeting_ledger, meeting_projection
from app.heimdal.media_ingress import iso_timestamp
from app.heimdal.meeting_ledger import (
    MeetingSession,
    MeetingSessionAdmissionError,
    MeetingSessionNotFoundError,
)

logger = logging.getLogger(__name__)


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)

# MVR-05B3: meeting writes carry the pre-05C mutation seal. The session, segment
# and projection reads stay on the explicitly-global meeting ledger (MVR-05B4c6);
# only the projection's finalization receipt is binding-scoped, read for the
# request binding. A presented carrier is always validated fail-closed.
router = APIRouter(
    prefix="/api/heimdal/meeting",
    tags=["heimdal"],
    dependencies=[Depends(seal_vault_mutation)],
)


class OpenSessionRequest(BaseModel):
    """Client-minted session identity plus opaque template selection."""

    session_id: str = Field(min_length=1)
    device_id: str = Field(min_length=1)
    template_selection: Dict[str, Any] = Field(default_factory=dict)


class CloseSessionRequest(BaseModel):
    """The client's declared final segment count for the session."""

    final_seq_count: int = Field(ge=0, le=meeting_ledger.MAX_SESSION_SEQ)


class SessionResponse(BaseModel):
    """One session's recorded lifecycle state."""

    session_id: str
    device_id: str
    template_selection: Dict[str, Any]
    opened_at: str
    closed: bool
    final_seq_count: Optional[int] = None
    closed_at: Optional[str] = None
    idempotent_replay: bool | None = None
    trace_id: str


def _session_response(
    session: MeetingSession, *, replay: bool, trace_id: str
) -> SessionResponse:
    return SessionResponse(
        session_id=session.session_id,
        device_id=session.device_id,
        template_selection=session.template_selection,
        opened_at=iso_timestamp(session.opened_at),
        closed=session.closed,
        final_seq_count=session.final_seq_count,
        closed_at=iso_timestamp(session.closed_at) if session.closed_at else None,
        idempotent_replay=True if replay else None,
        trace_id=trace_id,
    )


def _session_unknown(session_id: str, trace_id: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "error": "meeting_session_unknown",
            "message": (
                f"session {session_id!r} has no ledger record; open it via "
                "POST /api/heimdal/meeting/session first."
            ),
            "trace_id": trace_id,
        },
    )


def _ledger_failed(exc: Exception, trace_id: str) -> HTTPException:
    logger.error("meeting ledger operation failed trace_id=%s err=%s", trace_id, exc)
    return HTTPException(
        status_code=500,
        detail={
            "error": "meeting_ledger_failed",
            "message": (
                f"The meeting ledger could not complete the operation "
                f"({type(exc).__name__}). Retry — every operation on this surface "
                "is idempotent."
            ),
            "trace_id": trace_id,
        },
    )


def _session_refused(exc: MeetingSessionAdmissionError, trace_id: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"error": "meeting_session_refused", "message": str(exc), "trace_id": trace_id},
    )


def _require_cross_device_session(session_id: str) -> None:
    session = meeting_ledger.get_meeting_session(session_id)
    if session is None or session.ingress_source != meeting_ledger.SOURCE_CROSS_DEVICE:
        raise MeetingSessionNotFoundError(session_id)


@router.post("/session", response_model=SessionResponse, response_model_exclude_none=True)
def open_session(request: Request, body: OpenSessionRequest) -> SessionResponse:
    """Open a meeting session, idempotent by the client-minted identity."""
    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        session, created = meeting_ledger.open_meeting_session(
            session_id=body.session_id,
            device_id=body.device_id,
            template_selection=body.template_selection,
            trace_id=trace_id,
        )
    except MeetingSessionAdmissionError as exc:
        raise _session_refused(exc, trace_id) from exc
    except Exception as exc:
        # Raw driver errors (sqlite3/psycopg) propagate from the stores too;
        # every failure on this surface must carry the named
        # `meeting_ledger_failed` shape rather than an unnamed 500.
        raise _ledger_failed(exc, trace_id) from exc
    return _session_response(session, replay=not created, trace_id=trace_id)


@router.post("/{session_id}/close")
def close_session(
    request: Request, session_id: str, body: CloseSessionRequest
) -> Dict[str, Any]:
    """Close a session; a re-post replays the recorded close outcome."""
    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    # Close triggers finalization into HEIMDAL_MEETING_VAULT_ROOT, which need not be
    # the sealed compatibility binding: prove it before the close or any vault effect.
    try:
        meeting_root = meeting_finalization.configured_meeting_vault_root()
    except meeting_finalization.MeetingFinalizationError:
        meeting_root = None  # finalization reports its own misconfiguration
    if meeting_root is not None:
        require_compatibility_write_root(request, meeting_root)
    try:
        session, newly_closed = meeting_ledger.close_meeting_session(
            session_id=session_id, final_seq_count=body.final_seq_count
        )
    except MeetingSessionNotFoundError as exc:
        raise _session_unknown(session_id, trace_id) from exc
    except MeetingSessionAdmissionError as exc:
        raise _session_refused(exc, trace_id) from exc
    except Exception as exc:
        # Raw driver errors (sqlite3/psycopg) propagate from the stores too;
        # every failure on this surface must carry the named
        # `meeting_ledger_failed` shape rather than an unnamed 500.
        raise _ledger_failed(exc, trace_id) from exc

    # CDLM-08: session close triggers finalization. The close itself is
    # ledger truth and already durable; a finalization problem is reported
    # loudly in the response, never hidden and never a close failure.
    try:
        finalization = meeting_finalization.finalize_session(
            session_id, trace_id=trace_id
        )
    except Exception as exc:
        logger.error(
            "meeting finalization failed on close session=%s trace=%s: %s",
            session_id,
            trace_id,
            exc,
        )
        finalization = {
            "status": "failed",
            "error": type(exc).__name__,
        }
    response = _session_response(session, replay=not newly_closed, trace_id=trace_id)
    payload = response.model_dump(exclude_none=True)
    payload["finalization"] = finalization
    return payload


class UserNoteRequest(BaseModel):
    """One user-note write: client-minted identity, client-monotonic revision."""

    note_block_id: str = Field(min_length=1)

    @field_validator("note_block_id")
    @classmethod
    def _uuid_note_block_id(cls, value: str) -> str:
        """`note_block_id` is a client-minted UUID (per the task contract).

        This is also the namespace boundary: derived block ids are structured
        (`{session}:analysis:{type}`, `{session}:transcript:{seq}`), so
        requiring a UUID here makes it impossible to squat a derived id
        through the user-note surface and flood the refusal ledger.
        """
        try:
            UUID(value)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("note_block_id must be a client-minted UUID") from exc
        return value

    revision: int = Field(ge=1, le=1_000_000)
    text: str = Field(max_length=1_000_000)
    editor_identity: str = Field(min_length=1)


class UserNoteResponse(BaseModel):
    """The durable acknowledgement for one user-note revision."""

    outcome: str = "written"
    session_id: str
    note_block_id: str
    revision: int
    content_sha256: str
    idempotent_replay: bool | None = None
    trace_id: str


@router.post(
    "/{session_id}/user-note",
    response_model=UserNoteResponse,
    response_model_exclude_none=True,
)
def write_user_note(
    request: Request, session_id: str, body: UserNoteRequest
) -> UserNoteResponse:
    """Write one user-note revision through the ownership guard (CDLM-07).

    Idempotent by ``(note_block_id, revision)``; the 2xx exists only after the
    block content is durably written AND the ``heimdal.meeting.user_note.written``
    event is committed — the CDLM-01 ack-ordering family — so the client can
    retain-until-ack and resend safely. The write passes the shared block
    guard as the user's editor identity; a refusal (e.g. the block id belongs
    to a derived block) is a named 409 with content untouched.
    """
    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        _require_cross_device_session(session_id)

        writer = meeting_blocks.WriterIdentity(
            kind=meeting_blocks.WRITER_USER_EDITOR,
            editor_identity=body.editor_identity,
        )

        # Idempotent replay: the stored revision is the acknowledgement — but
        # the replay is still fully authorized through the guard (a wrong
        # editor, a derived block id, or a foreign session must never collect
        # a success ack by replaying identical text), and a reused revision
        # number carrying different text is a named conflict, not a false ack.
        existing = meeting_blocks.get_note_revision(body.note_block_id, body.revision)
        if existing is not None:
            # verify_only: the probe runs the full authorization chain and can
            # never mutate, so no concurrent revise race can turn this
            # replay-acknowledgement into a write.
            replay_auth = meeting_blocks.apply_block_write(
                session_id=session_id,
                writer=writer,
                action=meeting_blocks.ACTION_REVISE,
                block_id=body.note_block_id,
                verify_only=True,
            )
            if not replay_auth.allowed:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "block_write_refused",
                        "message": replay_auth.reason,
                        "state": "not_acknowledged",
                        "trace_id": trace_id,
                    },
                )
            if existing["text"] != body.text:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "note_revision_conflict",
                        "message": (
                            f"revision {body.revision} of this note was already "
                            "acknowledged with different text; revisions are "
                            "immutable — send the new text as the next revision."
                        ),
                        "trace_id": trace_id,
                    },
                )
            digest = hashlib.sha256(existing["text"].encode("utf-8")).hexdigest()
            return UserNoteResponse(
                session_id=session_id,
                note_block_id=body.note_block_id,
                revision=body.revision,
                content_sha256=digest,
                idempotent_replay=True,
                trace_id=trace_id,
            )

        # Authorization precedes revision-state disclosure: an unauthorized
        # writer gets the refusal (and its audit row), never the note's latest
        # revision number.
        block = meeting_blocks.get_block(body.note_block_id)
        if block is not None:
            pre_auth = meeting_blocks.apply_block_write(
                session_id=session_id,
                writer=writer,
                action=meeting_blocks.ACTION_REVISE,
                block_id=body.note_block_id,
                verify_only=True,
            )
            if not pre_auth.allowed:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "block_write_refused",
                        "message": pre_auth.reason,
                        "state": "not_acknowledged",
                        "trace_id": trace_id,
                    },
                )

        # Client-monotonic revisions: a new write must advance past every
        # acknowledged revision of this note (gaps allowed); a lower or equal
        # number that is not an exact replay is stale.
        history = meeting_blocks.note_revisions(body.note_block_id)
        latest_acked = max((rev["revision"] for rev in history), default=0)
        if body.revision <= latest_acked:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stale_note_revision",
                    "message": (
                        f"revision {body.revision} is not ahead of the latest "
                        f"acknowledged revision {latest_acked}; note revisions are "
                        "client-monotonic."
                    ),
                    "trace_id": trace_id,
                },
            )

        if block is None:
            outcome = meeting_blocks.apply_block_write(
                session_id=session_id,
                writer=writer,
                action=meeting_blocks.ACTION_CREATE,
                block_id=body.note_block_id,
                block_type=meeting_blocks.TYPE_USER_NOTE,
                content=body.text,
            )
        else:
            # The guard authorizes and treats same-content revises as replays
            # internally; the route never bypasses it.
            outcome = meeting_blocks.apply_block_write(
                session_id=session_id,
                writer=writer,
                action=meeting_blocks.ACTION_REVISE,
                block_id=body.note_block_id,
                content=body.text,
            )
        if not outcome.allowed:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "block_write_refused",
                    "message": outcome.reason,
                    "state": "not_acknowledged",
                    "trace_id": trace_id,
                },
            )

        digest = hashlib.sha256(body.text.encode("utf-8")).hexdigest()
        if not _emit_user_note_event(
            {
                "session_id": session_id,
                "note_block_id": body.note_block_id,
                "revision": body.revision,
                "editor_identity": body.editor_identity,
                "content_sha256": digest,
            },
            trace_id=trace_id,
        ):
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "note_event_commit_failed",
                    "state": "not_acknowledged",
                    "message": (
                        "The user-note event could not be committed, so the revision "
                        "was not acknowledged. Re-send the same note_block_id and "
                        "revision — the write is idempotent."
                    ),
                    "trace_id": trace_id,
                },
            )

        meeting_blocks.insert_note_revision(
            body.note_block_id, body.revision, body.text, body.editor_identity
        )
        return UserNoteResponse(
            session_id=session_id,
            note_block_id=body.note_block_id,
            revision=body.revision,
            content_sha256=digest,
            trace_id=trace_id,
        )
    except MeetingSessionNotFoundError as exc:
        raise _session_unknown(session_id, trace_id) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise _ledger_failed(exc, trace_id) from exc


def _emit_user_note_event(payload: Dict[str, Any], *, trace_id: str) -> bool:
    """Commit the user-note event; True once at least one sink persisted it.

    Same sink discipline as the admission seam (`media_ingress._emit_admission_event`).
    """
    evt = make_outbox_event(
        event=HEIMDAL_MEETING_USER_NOTE_WRITTEN,
        source="heimdal.meeting.blocks",
        payload=payload,
        trace_id=trace_id,
        event_provenance=_configured_event_provenance(),
    )
    emitted = False
    try:
        emitted = outbox_service.append_jsonl_outbox_event(
            _resolve_note_outbox_path(), evt, default_source="heimdal.meeting.blocks"
        )
    except Exception as exc:
        logger.warning("user-note event jsonl write failed trace_id=%s err=%s", trace_id, exc)
    # Ask the outbox policy whether a self-owned write will actually connect,
    # instead of re-deriving that from STORE_BACKEND/DATABASE_URL here (#4214
    # D1). Two reasons: the local predicate was narrower than the connection's
    # own resolver, and — since the memory-mode skip branch landed — a write
    # that skips returns normally, so `emitted = True` below would report
    # success for an event no sink took (#4214 D2/D3 failure class).
    if not outbox_service.self_owned_write_would_skip():
        outbox_evt = outbox_service.coerce_outbox_event(
            evt, default_source="heimdal.meeting.blocks"
        )
        if outbox_evt is not None:
            try:
                outbox_service.write_outbox_event(
                    outbox_evt,
                    idempotency_key=outbox_service.derive_idempotency_key(
                        outbox_evt.event,
                        f"{payload['note_block_id']}\x1f{payload['revision']}",
                        str(payload["content_sha256"]),
                    ),
                    producer="heimdal.meeting.user_note",
                )
                emitted = True
            except Exception as exc:
                logger.warning(
                    "user-note event db outbox write failed trace_id=%s err=%s",
                    trace_id,
                    exc,
                )
    return emitted


def _resolve_note_outbox_path() -> Path:
    env_path = os.getenv("INDEX_OUTBOX_PATH")
    if env_path:
        return Path(env_path)
    return Path(INDEX_OUTBOX_PATH)


@router.get("/{session_id}/projection")
@scoped_route_read
def projection(request: Request, session_id: str) -> Dict[str, Any]:
    """The iPad's poll target (CDLM-06): transcript + analysis projections.

    Side-effect-free: assembles from the ledger and durable projection state,
    derives nothing. Blocks are explicitly revisable projections, never
    canonical truth (INV-CDLM-5) — every block carries revision, derived_from,
    template, and engine provenance.
    """
    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        _require_cross_device_session(session_id)
        report = meeting_projection.build_projection(session_id)
        report["finalization"] = _request_finalization(session_id)
    except MeetingSessionNotFoundError as exc:
        raise _session_unknown(session_id, trace_id) from exc
    except Exception as exc:
        raise _ledger_failed(exc, trace_id) from exc
    report["trace_id"] = trace_id
    return report


def _request_finalization(session_id: str) -> Dict[str, Any] | None:
    """The finalization receipt of the request's binding only.

    A scoped read reads its own binding's row of the binding-scoped receipt table
    (a zero-binding selection has none); a carrier-free read is unchanged.
    """
    scoped = current_scoped_route_read()
    if scoped is None:
        return meeting_finalization.latest_receipt(session_id)
    if scoped.vault_binding_id is None:
        return None
    return meeting_finalization.latest_receipt_for_binding(
        session_id, vault_binding_id=scoped.vault_binding_id
    )


@router.get(
    "/{session_id}/segments",
    dependencies=[Depends(resolve_optional_scoped_read_context)],
)
def gap_report(request: Request, session_id: str) -> Dict[str, Any]:
    """The gap report: what the hub durably holds for this session (INV-CDLM-9)."""
    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        _require_cross_device_session(session_id)
        report = meeting_ledger.build_gap_report(session_id)
    except MeetingSessionNotFoundError as exc:
        raise _session_unknown(session_id, trace_id) from exc
    except Exception as exc:
        # Raw driver errors (sqlite3/psycopg) propagate from the stores too;
        # every failure on this surface must carry the named
        # `meeting_ledger_failed` shape rather than an unnamed 500.
        raise _ledger_failed(exc, trace_id) from exc
    report["trace_id"] = trace_id
    return report


__all__ = ["router", "OpenSessionRequest", "CloseSessionRequest", "SessionResponse"]


class DeviceNoticeAcknowledgementRequest(BaseModel):
    """A device's one-time acknowledgement of the participant notice (#6774)."""

    device_id: str = Field(min_length=1, max_length=200)
    notice_language: str = Field(min_length=2, max_length=8)
    notice_sha256: str = Field(min_length=64, max_length=64)


@router.get("/device/notice")
def device_notice(request: Request, device_id: str) -> Dict[str, Any]:
    """The participant notice and whether ``device_id`` has acknowledged its current text."""
    from app.meeting_context.capture_controller import notice_payload
    from app.meeting_context.notice_acknowledgement import current_notice_acknowledgement

    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    return {
        "notice": notice_payload(),
        "notice_acknowledgement": current_notice_acknowledgement(device_id.strip()),
    }


@router.post("/device/acknowledge")
def acknowledge_device_notice(
    request: Request, body: DeviceNoticeAcknowledgementRequest
) -> Dict[str, Any]:
    """Record that the user acknowledged the current notice on this device, once (#6774).

    Later starts from the device need no acknowledgement in the command; a changed notice text
    has a new hash and needs a new acknowledgement. A stale hash is refused (409).
    """
    from app.meeting_context.notice_acknowledgement import (
        NoticeAcknowledgementMismatch,
        record_notice_acknowledgement,
    )

    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        acknowledgement = record_notice_acknowledgement(
            device_id=body.device_id,
            notice_language=body.notice_language,
            notice_sha256=body.notice_sha256,
        )
    except NoticeAcknowledgementMismatch as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "notice_acknowledgement_mismatch", "message": str(exc), "trace_id": trace_id},
        ) from exc
    return {"notice_acknowledgement": acknowledgement}


# ---------------------------------------------------------------------------
# Device-driven live meetings (#6773, feature #6772)
# ---------------------------------------------------------------------------


class DeviceMeetingStartRequest(BaseModel):
    """A capture device starts a live-assisted meeting; the notice is needed only once (#6774)."""

    device_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    source: str = Field(default="manual", pattern=r"^(manual|teams)$")
    title: str = Field(default="", max_length=200)
    agenda: str = Field(default="", max_length=2000)
    notice_language: Optional[str] = Field(default=None, pattern=r"^(sv|en)$")
    acknowledged_notice_sha256: Optional[str] = Field(default=None, max_length=64)


class DeviceMeetingControlRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    #: On stop: the device's last segment number, so audio lost just before stop is reported.
    last_seq: Optional[int] = Field(default=None, ge=0)


def _device_refusal(exc: Exception, trace_id: str) -> HTTPException:
    from app.heimdal.desktop_capture_start import CaptureStartRefused
    from app.meeting_context.capture_controller import MeetingCaptureControlError

    if isinstance(exc, CaptureStartRefused):
        return HTTPException(
            status_code=403,
            detail={
                "error": "capture_start_refused",
                "refusals": list(exc.decision.refusals),
                "trace_id": trace_id,
            },
        )
    if isinstance(exc, MeetingCaptureControlError):
        status = 422 if exc.code.startswith("segment_") else 409
        return HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": str(exc), "trace_id": trace_id},
        )
    raise exc


def _device_status(status: Dict[str, Any]) -> Dict[str, Any]:
    from fastapi.encoders import jsonable_encoder

    return {"capture": jsonable_encoder(status)}


@router.post("/device/start")
def start_device_meeting(request: Request, body: DeviceMeetingStartRequest) -> Dict[str, Any]:
    """Start a live-assisted meeting fed by the device's own audio segments.

    The consent receipt and later the transcript go to the configured meeting vault, which must be
    the hub's selected vault. A device that never acknowledged the current notice is refused.
    """
    from app.api.meeting_capture_authority import compatibility_binding_id
    from app.meeting_context.capture_controller import MEETING_CAPTURE
    from app.meeting_context.device_audio import DeviceAudioInput

    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        meeting_root = meeting_finalization.configured_meeting_vault_root()
    except meeting_finalization.MeetingFinalizationError:
        meeting_root = None
    binding_id = compatibility_binding_id(meeting_root) if meeting_root is not None else None
    if meeting_root is None or binding_id is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "meeting_vault_unavailable",
                "message": "No registered meeting vault is configured on the hub.",
                "trace_id": trace_id,
            },
        )
    require_compatibility_write_root(request, meeting_root)
    device_id = body.device_id.strip()
    try:
        status = MEETING_CAPTURE.start(
            explicit_user_start=True,
            notice_language=body.notice_language,  # type: ignore[arg-type]
            acknowledged_notice_sha256=body.acknowledged_notice_sha256,
            title=body.title,
            agenda=body.agenda,
            vault_root=meeting_root,
            vault_binding_id=binding_id,
            trace_id=trace_id,
            device_input=DeviceAudioInput(device_id=device_id),
            source=body.source,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to 403/409 or re-raised
        raise _device_refusal(exc, trace_id) from exc
    return _device_status(status)


@router.post("/device/{session_id}/audio")
async def post_device_meeting_audio(
    request: Request, session_id: str, device_id: str, seq: int
) -> Dict[str, Any]:
    """One numbered segment of 16 kHz mono 16-bit PCM WAV, at most 20 s.

    A repeated ``seq`` is acknowledged again without being captured twice; skipped numbers are
    reported as gaps. Audio posted while the meeting is paused or stopped is refused (409).
    """
    from app.meeting_context.capture_controller import (
        MEETING_CAPTURE,
        MeetingCaptureControlError,
    )
    from app.meeting_context.device_audio import (
        MAX_SEGMENT_BYTES,
        DeviceSegmentRejected,
        decode_segment,
    )

    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_SEGMENT_BYTES:
        raise _device_refusal(
            MeetingCaptureControlError("segment_too_long", "A segment may be at most 20 seconds."),
            trace_id,
        )
    data = await request.body()
    try:
        pcm = decode_segment(data)
        receipt = MEETING_CAPTURE.push_audio(
            device_id=device_id.strip(), session_id=session_id, seq=seq, pcm=pcm
        )
    except DeviceSegmentRejected as exc:
        raise _device_refusal(MeetingCaptureControlError(exc.code, str(exc)), trace_id) from exc
    except Exception as exc:  # noqa: BLE001 - mapped to 409/422 or re-raised
        raise _device_refusal(exc, trace_id) from exc
    return receipt


def _device_control(
    request: Request, session_id: str, body: DeviceMeetingControlRequest, command: str
) -> Dict[str, Any]:
    from app.meeting_context.capture_controller import MEETING_CAPTURE

    trace_id = _trace_id(request)
    _assert_lan_posture(request, trace_id)
    try:
        status = MEETING_CAPTURE.device_command(
            device_id=body.device_id.strip(),
            session_id=session_id,
            command=command,
            last_seq=body.last_seq if command == "stop" else None,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to 409 or re-raised
        raise _device_refusal(exc, trace_id) from exc
    return _device_status(status)


@router.post("/device/{session_id}/pause")
def pause_device_meeting(
    request: Request, session_id: str, body: DeviceMeetingControlRequest
) -> Dict[str, Any]:
    return _device_control(request, session_id, body, "pause")


@router.post("/device/{session_id}/resume")
def resume_device_meeting(
    request: Request, session_id: str, body: DeviceMeetingControlRequest
) -> Dict[str, Any]:
    return _device_control(request, session_id, body, "resume")


@router.post("/device/{session_id}/stop")
def stop_device_meeting(
    request: Request, session_id: str, body: DeviceMeetingControlRequest
) -> Dict[str, Any]:
    """Stop the meeting, then write its transcript inside a governed, context-bound window.

    Without that authority nothing is written; the meeting stays closed with ``finalize``
    available on the Companion shell.
    """
    from app.api.meeting_capture_authority import governed_authorize
    from app.meeting_context.capture_controller import MEETING_CAPTURE

    stopped = _device_control(request, session_id, body, "stop")
    if "finalize" not in stopped["capture"].get("controls", []):
        return stopped
    trace_id = _trace_id(request)
    meeting = MEETING_CAPTURE.device_meeting(
        device_id=body.device_id.strip(), session_id=session_id
    )
    try:
        authorize = governed_authorize(
            request,
            binding_id=meeting.vault_binding_id,
            action=meeting_finalization.FINALIZATION_WRITE_ACTION,
            write_class=meeting_finalization.FINALIZATION_WRITE_CLASS,
        )
        status = MEETING_CAPTURE.finalize(
            vault_binding_id=meeting.vault_binding_id,
            authorize=authorize,
            meeting_id=session_id,
        )
    except Exception:  # noqa: BLE001 - no governed authority: nothing written, finalize stays
        logger.warning(
            "device meeting finalization deferred trace_id=%s binding=%s",
            trace_id,
            meeting.vault_binding_id,
            exc_info=True,
        )
        return stopped
    return _device_status(status)
