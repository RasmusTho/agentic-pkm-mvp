"""Canvas Chat session API routes.

POST   /api/canvas/sessions                  — open session, return session_id
POST   /api/canvas/sessions/{id}/edits       — apply body edit
POST   /api/canvas/sessions/{id}/governance  — submit governance action
DELETE /api/canvas/sessions/{id}/edits/last  — undo last body edit
DELETE /api/canvas/sessions/{id}             — close session

Gated by CANVAS_ENABLED env var (must be "1" or truthy to enable; default off).
All session state is in-memory for the lifetime of the API process.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.meeting_context.note_review import NoteAcceptRequest, NoteProposalRequest
from app.meeting_context.sidecar_cards import MeetingQuestionRequest

from app.services.artifact_identity import resolve_note_artifact_identity
from app.chat.canvas_writer import CanvasWriter, GovernanceBearingMutationError
from app.text.helpers import content_hash as _content_hash, split_frontmatter as _split_frontmatter
from app.write_guard import WritesBlockedError
from app.chat.coauthoring_cognition import CoAuthoringCognition, CoAuthoringUnavailableError
from app.chat.governance_router import GovernanceActionType, GovernanceRouter
from app.components.llm.intent_classifier import (
    IntentClass,
    IntentClassification,
    IntentClassifierCognition,
    ProductIntentJudgmentClient,
)
from app.chat.session_log import SessionLog, SessionLogWriter
from app.api.routes.vault_resolution import (
    compatibility_vault_root,
    compatibility_vault_root_or_selection_required,
)
from app.api.compatibility_mutation import (
    require_compatibility_write_root,
    require_compatibility_write_target,
    seal_vault_mutation,
)
from app.reasoning.facade import ReasoningModeFacade, get_reasoning_mode_facade
from app.instance.compatibility_binding import (
    CompatibilityBindingUnavailableError,
    compatibility_binding_for_root,
)
from app.orientation.leave_point_cursor import capture_leave_point_cursor
from app.panel.canvas_pipeline import CanvasPanelPipeline
from app.panel.confirmation import _proposal_store as _panel_proposal_store

logger = logging.getLogger(__name__)

# In-memory session registry — process lifetime only.
_sessions: dict[str, SessionLog] = {}


def _seal_canvas_session_target(request: Request) -> None:
    """Every canvas route is a vault-bound mutation (MVR-05B3 pre-05C seal).

    ``seal_vault_mutation`` proves the process selection is the sole
    compatibility binding. A session route writes the root its session was
    opened on, so that pinned root must be the same binding: a session opened
    before the compatibility picker moved fails ``capability_not_ready`` rather
    than writing the previous binding.
    """

    session_id = request.path_params.get("session_id")
    session = _sessions.get(session_id) if isinstance(session_id, str) else None
    if session is not None and session.vault_root is not None:
        require_compatibility_write_root(request, session.vault_root.expanduser().resolve())


router = APIRouter(
    prefix="/canvas",
    tags=["canvas"],
    dependencies=[Depends(seal_vault_mutation), Depends(_seal_canvas_session_target)],
)


@dataclass(frozen=True)
class _AppliedBodyEdit:
    edit_id: str
    body_before: str
    body_after: str
    change_summary: str


_edit_history: dict[str, list[_AppliedBodyEdit]] = {}
_undone_history: dict[str, list[_AppliedBodyEdit]] = {}


def _canvas_enabled() -> bool:
    return os.getenv("CANVAS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def _require_canvas() -> None:
    if not _canvas_enabled():
        raise HTTPException(status_code=403, detail="Canvas surface is disabled (CANVAS_ENABLED=0)")


def _get_vault_root() -> Path:
    return compatibility_vault_root()


def _get_vault_root_or_picker(
    *,
    requested_note_path: str | None = None,
    require_initialized: bool = True,
) -> Path | JSONResponse:
    return compatibility_vault_root_or_selection_required(
        requested_note_path=requested_note_path,
        require_initialized=require_initialized,
    )


def _session_vault_root(session: SessionLog) -> Path:
    if session.vault_root is not None:
        return session.vault_root.expanduser().resolve()
    return _get_vault_root()


def _session_vault_root_or_picker(session: SessionLog) -> Path | JSONResponse:
    if session.vault_root is not None:
        return session.vault_root.expanduser().resolve()
    return _get_vault_root_or_picker()


def _coauthor_facade_factory() -> ReasoningModeFacade:
    """Reasoning facade used by the co-authoring cognition.

    Indirected through a module-level function so tests can substitute a
    deterministic stub without a live LLM provider.
    """
    return get_reasoning_mode_facade()


def _intent_classifier_judgment_client() -> ProductIntentJudgmentClient | None:
    """Optional test injection; None uses the configured, authenticated Product client."""
    return None


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class OpenSessionRequest(BaseModel):
    note_path: str
    label: str = "canvas-session"


class OpenSessionResponse(BaseModel):
    session_id: str
    note_path: str
    log_path: str


class EditRequest(BaseModel):
    new_body: str
    change_summary: str
    content_hash: str | None = None


class EditResponse(BaseModel):
    session_id: str
    ok: bool


class CoAuthorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str
    change_summary: str | None = None


class CoAuthorResponse(BaseModel):
    session_id: str
    applied_body: str
    change_summary: str
    generated: bool


class UndoResponse(BaseModel):
    session_id: str
    ok: bool
    undo_id: str
    original_edit_id: str


class GovernanceRequest(BaseModel):
    action_type: str
    payload: dict[str, Any] = {}


class GovernanceHandoffRef(BaseModel):
    """Structured reference returned when a canvas intent is routed to the Panel.

    Surfaces the staged Panel intent so the UI can correlate the canvas
    co-authoring intent with the Panel proposal it produced. The note is never
    mutated on this path — execution stays in the gated Panel pipeline.
    """

    status: Literal["routed_to_panel"] = "routed_to_panel"
    intent_id: str
    action_type: str
    detail: str = (
        "Governance-bearing — routed to the gated Panel pipeline; "
        "note body left unchanged."
    )


class GovernanceResponse(BaseModel):
    intent_id: str
    session_id: str
    artifact_id: str
    action_type: str
    status: Literal["routed_to_panel"] = "routed_to_panel"


class ExploratoryResponse(BaseModel):
    """Returned when a canvas intent is classified as exploratory.

    Exploratory intent is read-only and non-mutating: no body is generated,
    no edit is applied, and the note is left unchanged. Per
    ``HYBRID_CHAT_INTEGRATION_SCHEMA.md`` :: Intent Classes, exploratory intent
    "does not itself authorize durable mutation".
    """

    status: Literal["exploratory_no_edit"] = "exploratory_no_edit"
    session_id: str
    detail: str = (
        "Exploratory intent — read-only response; note body left unchanged."
    )


class UnknownIntentReask(BaseModel):
    """Returned when intent classification failed schema validation (UNKNOWN).

    The explicit landing surface for ``IntentClass.UNKNOWN`` (KERNEL-07): the
    request degrades to read-only handling — no body is generated, no edit is
    applied, nothing is staged — and the response carries a re-ask affordance
    so the surface can prompt the user to rephrase. This replaces the former
    silent ``CO_AUTHORING`` fall-through, which converted classification
    failures into body edits.
    """

    status: Literal["unknown_intent_reask"] = "unknown_intent_reask"
    session_id: str
    reask: bool = True
    detail: str = (
        "Could not reliably classify the intent — no edit was applied. "
        "Please rephrase the request (for example, name the edit you want, "
        "or ask a question about the note)."
    )


class CloseResponse(BaseModel):
    session_id: str
    log_path: str


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _validate_note_path(note_path_str: str, vault_root: Path) -> Path:
    """Validate and resolve note path to be within vault_root.

    Rejects absolute paths; only relative paths are accepted.
    """
    if not note_path_str:
        raise ValueError("note_path cannot be empty")
    if Path(note_path_str).is_absolute():
        raise ValueError("note_path must be relative to vault_root")
    candidate = (vault_root / note_path_str).resolve()
    try:
        candidate.relative_to(vault_root)
    except ValueError:
        raise ValueError("note_path escapes vault_root")
    return candidate


def _note_body(note_path: Path) -> str:
    content = note_path.read_text(encoding="utf-8")
    _, body = _split_frontmatter(content)
    return body


def _runtime_channel() -> str:
    raw = (
        os.getenv("PKM_ENVIRONMENT")
        or os.getenv("CHANNEL")
        or os.getenv("PKM_CHANNEL")
        or ""
    ).strip().lower()
    return raw if raw in {"dev", "test", "prod"} else "unknown"


def _runtime_vault_id(vault_root: Path) -> str:
    try:
        from app.settings.runtime import get_settings_bundle

        bundle = get_settings_bundle()
        configured = getattr(getattr(getattr(bundle, "instance", None), "vault", None), "name", None)
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
    except Exception:
        pass
    return vault_root.name or "default"


def _capture_leave_point_for_session(
    session: SessionLog,
    *,
    source_kind: Literal["artifact_activation", "canvas_session", "session_end"],
    capture_reason: Literal["artifact_focus", "artifact_interaction", "session_end"],
) -> None:
    vault_root = _session_vault_root(session)
    try:
        safe_note_path = str(session.note_path.relative_to(vault_root))
        identity = resolve_note_artifact_identity(
            artifact_path=session.note_path,
            vault_root=vault_root,
            safe_note_path=safe_note_path,
            body=session.note_path.read_text(encoding="utf-8"),
            heal_missing_uuid=False,
        )
        if identity.artifact_id is None:
            return
        capture_leave_point_cursor(
            vault_id=_runtime_vault_id(vault_root),
            channel=_runtime_channel(),
            artifact_uuid=identity.artifact_id,
            source_kind=source_kind,
            source_ref_id=safe_note_path,
            capture_reason=capture_reason,
            last_session_id=session.session_id,
            content_hash_at_capture=_content_hash(session.note_path.read_text(encoding="utf-8")),
            vault_binding_id=_leave_point_binding(vault_root),
        )
    except Exception:
        return


def _leave_point_binding(vault_root: Path) -> str | None:
    """The binding this carrier-free capture proves for its session root (MVR-05B4c4).

    An unprovable root captures an unstamped (legacy display-name only) cursor.
    """

    try:
        return compatibility_binding_for_root(vault_root)
    except CompatibilityBindingUnavailableError:
        return None


@router.post("/sessions", response_model=OpenSessionResponse)
def open_session(req: OpenSessionRequest) -> OpenSessionResponse | JSONResponse:
    _require_canvas()
    vault_root = _get_vault_root_or_picker(requested_note_path=req.note_path)
    if isinstance(vault_root, JSONResponse):
        return vault_root
    try:
        note_path = _validate_note_path(req.note_path, vault_root)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log_writer = SessionLogWriter(vault_root=vault_root)
    session = log_writer.open_session(note_path, req.label)
    _sessions[session.session_id] = session
    _edit_history[session.session_id] = []
    _undone_history[session.session_id] = []
    _capture_leave_point_for_session(
        session,
        source_kind="artifact_activation",
        capture_reason="artifact_focus",
    )
    return OpenSessionResponse(
        session_id=session.session_id,
        note_path=str(session.note_path),
        log_path=str(session.log_path),
    )


@router.get("/sessions/{session_id}/meeting-sidecar/{meeting_id}")
def read_meeting_sidecar(session_id: str, meeting_id: str) -> dict[str, Any]:
    """Private, read-only meeting sidecar inside an open canvas Chat session (#6708, D6).

    The Chat host is authorized by an open canvas session; the sidecar is one read-only
    assistant message rendered from the same view the Companion shell shows. No action is
    declared and nothing is written to the session log, the note or the meeting.
    """

    from fastapi.encoders import jsonable_encoder

    from app.meeting_context.sidecar_cards import read_sidecar_view, render_chat_text

    _require_canvas()
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="Canvas session not found")
    view = read_sidecar_view(meeting_id, host="chat")
    return {
        "view": jsonable_encoder(view),
        "message": {"role": "assistant", "read_only": True, "text": render_chat_text(view)},
    }


@router.get("/sessions/{session_id}/meeting-capture")
def read_meeting_capture(session_id: str) -> dict[str, Any]:
    """Read-only desktop meeting capture state inside an open canvas Chat session (#6770, D6).

    Control stays on the Companion shell in v1; Chat shows the state and declares no action.
    """

    from fastapi.encoders import jsonable_encoder

    from app.meeting_context.capture_controller import MEETING_CAPTURE

    _require_canvas()
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="Canvas session not found")
    status = dict(MEETING_CAPTURE.status())
    status["controls"] = []
    return {"capture": jsonable_encoder(status), "read_only": True}


@router.post("/sessions/{session_id}/meeting-sidecar/{meeting_id}/questions")
def ask_meeting_sidecar_question(
    session_id: str, meeting_id: str, req: MeetingQuestionRequest
) -> dict[str, Any]:
    """Ask a direct question from the Chat sidecar inside an open canvas session (#6763, D6).

    Same gates as the sidecar read. The answer is a private, read-only assistant message;
    nothing is written to the session log, the note or the meeting.
    """

    from fastapi.encoders import jsonable_encoder

    from app.meeting_context.direct_question import ask_meeting_question
    from app.meeting_context.sidecar_cards import read_sidecar_view, render_chat_text

    _require_canvas()
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="Canvas session not found")
    answer = ask_meeting_question(meeting_id=meeting_id, question=req.question)
    view = read_sidecar_view(meeting_id, host="chat")
    return {
        "answer": jsonable_encoder(answer),
        "view": jsonable_encoder(view),
        "message": {"role": "assistant", "read_only": True, "text": render_chat_text(view)},
    }


def _note_review_error(exc: Exception) -> HTTPException:
    from app.meeting_context.note_proposal import MeetingNoteProposalError, UnknownNoteProposalError

    if isinstance(exc, UnknownNoteProposalError):
        return HTTPException(status_code=404, detail={"error": "note_proposal_not_found"})
    if isinstance(exc, MeetingNoteProposalError):
        return HTTPException(
            status_code=409, detail={"error": "note_proposal_refused", "message": str(exc)}
        )
    raise exc


def _chat_session_vault_root(session_id: str) -> Path:
    """The vault the open canvas Chat session is pinned to (never a process-global root)."""

    _require_canvas()
    session = _sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Canvas session not found")
    return _session_vault_root(session)


@router.get("/sessions/{session_id}/meeting-sidecar/{meeting_id}/note-draft")
def read_meeting_note_draft(session_id: str, meeting_id: str) -> dict[str, Any]:
    """Editable post-meeting note draft in an open canvas Chat session (#6764). Writes nothing."""

    from app.meeting_context.note_review import read_note_draft

    vault_root = _chat_session_vault_root(session_id)
    try:
        return read_note_draft(meeting_id, vault_root=vault_root)
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc


@router.post("/sessions/{session_id}/meeting-sidecar/{meeting_id}/note-proposals")
def create_meeting_note_proposal(
    session_id: str, meeting_id: str, req: NoteProposalRequest
) -> dict[str, Any]:
    """Build a transcript-verified note proposal from Chat (#6764). Writes nothing."""

    from app.meeting_context.note_review import create_note_proposal

    vault_root = _chat_session_vault_root(session_id)
    try:
        payload = create_note_proposal(meeting_id, req, vault_root=vault_root)
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc
    payload["message"] = {"role": "assistant", "read_only": True, "text": payload["preview"]}
    return payload


@router.post("/sessions/{session_id}/meeting-sidecar/{meeting_id}/note-proposals/{proposal_id}/accept")
def accept_meeting_note_proposal(
    session_id: str, meeting_id: str, proposal_id: str, req: NoteAcceptRequest, request: Request
) -> dict[str, Any]:
    """The user's explicit acceptance from Chat: APPLY the stored proposal by id (#6764)."""

    from app.meeting_context.note_review import accept_note_proposal, stored_target

    vault_root = _chat_session_vault_root(session_id)
    try:
        target = stored_target(meeting_id, proposal_id)
        require_compatibility_write_target(request, vault_root / target)
        return accept_note_proposal(meeting_id, proposal_id, req, vault_root=vault_root)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc


@router.post("/sessions/{session_id}/edits", response_model=EditResponse)
def apply_edit(session_id: str, req: EditRequest) -> EditResponse | JSONResponse:
    _require_canvas()
    session = _sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    vault_root = _session_vault_root_or_picker(session)
    if isinstance(vault_root, JSONResponse):
        return vault_root
    if req.content_hash is not None:
        current_hash = _content_hash(session.note_path.read_text(encoding="utf-8"))
        if current_hash != req.content_hash:
            raise HTTPException(status_code=409, detail="content_hash mismatch")
    body_before = _note_body(session.note_path)
    log_writer = SessionLogWriter(vault_root=vault_root)
    writer = CanvasWriter(vault_root=vault_root, log_writer=log_writer)
    try:
        writer.apply_edit(session, req.new_body, req.change_summary)
    except WritesBlockedError as exc:
        raise _writeguard_blocked_http(exc) from exc
    except GovernanceBearingMutationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    body_after = _note_body(session.note_path)
    _edit_history.setdefault(session_id, []).append(
        _AppliedBodyEdit(
            edit_id=str(uuid4()),
            body_before=body_before,
            body_after=body_after,
            change_summary=req.change_summary,
        )
    )
    _capture_leave_point_for_session(
        session,
        source_kind="canvas_session",
        capture_reason="artifact_interaction",
    )
    return EditResponse(session_id=session_id, ok=True)


def _governance_intent_payload(
    original_request: str,
    classification: IntentClassification | None,
) -> dict[str, Any]:
    """Build the proposal payload carrying the original governance intent (#1772).

    The payload is proposal-class context for human review/execution in the
    gated Panel pipeline — it never authorizes auto-execution. Every routed
    handoff carries at least the original natural-language request text:

    - ``intent_classifier`` path: adds the classified fields
      (``intent_class``, ``classified_action_type``, and the classifier
      rationale when one was produced).
    - ``body_frontmatter_backstop`` path (the defense-in-depth
      ``GovernanceBearingMutationError`` branches): no classified fields exist
      — the classifier labeled the intent co-authoring or was degraded — so
      only the original request text and the routing marker are supplied.
      Backstop payloads never fabricate classifier fields.
    """
    payload: dict[str, Any] = {"original_request": original_request.strip()}
    if classification is None:
        payload["routed_via"] = "body_frontmatter_backstop"
        return payload
    payload["routed_via"] = "intent_classifier"
    payload["intent_class"] = classification.intent_class.value
    if classification.action_type is not None:
        payload["classified_action_type"] = classification.action_type.value
    if classification.rationale:
        payload["classifier_rationale"] = classification.rationale
    return payload


def _route_governance_bearing(
    session: SessionLog,
    vault_root: Path,
    action_type: GovernanceActionType = GovernanceActionType.FRONTMATTER_UPDATE,
    *,
    original_request: str,
    classification: IntentClassification | None = None,
) -> GovernanceHandoffRef:
    """Route a governance-bearing co-authoring generation to the Panel pipeline.

    Used when the intent classifier (or the body-frontmatter defense-in-depth
    backstop) determines the intent is governance-bearing. The note is never
    mutated here; an intent is queued through ``GovernanceRouter`` so the gated
    Panel admission path owns execution.

    ``action_type`` is supplied by the intent classifier on the intent path,
    giving the correct ``GovernanceActionType`` to the Panel pipeline. When called
    from the defense-in-depth ``except GovernanceBearingMutationError`` branches
    the default ``FRONTMATTER_UPDATE`` is kept as the conservative backstop.

    ``original_request`` (the user's natural-language intent) and the
    ``classification`` (when the intent classifier routed) are threaded into the
    staged proposal payload via :func:`_governance_intent_payload` so Panel
    review shows what the human actually asked for. This is proposal-class
    context only — execution authority is unchanged and stays behind the
    explicit Panel confirmation path.

    Returns a :class:`GovernanceHandoffRef` carrying the staged Panel
    ``intent_id`` and ``action_type`` so the caller can surface a structured
    handoff reference (a 409 with this body). Raises ``HTTPException(409)``
    only when the note artifact identity is unresolved and no Panel proposal
    could be staged.
    """
    log_writer = SessionLogWriter(vault_root=vault_root)
    safe_note_path = str(session.note_path.relative_to(vault_root))
    identity = resolve_note_artifact_identity(
        artifact_path=session.note_path,
        vault_root=vault_root,
        safe_note_path=safe_note_path,
    )
    if identity.artifact_id is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "Co-authoring generation is governance-bearing — routed to the "
                "gated governance pipeline; note body left unchanged."
            ),
        )
    pipeline = CanvasPanelPipeline(
        proposal_store=_panel_proposal_store,
        artifact_id=identity.artifact_id,
        note_path=safe_note_path,
    )
    gov = GovernanceRouter(panel_pipeline=pipeline, session_log_writer=log_writer)
    try:
        pending = gov.request_governance_action(
            session,
            action_type,
            _governance_intent_payload(original_request, classification),
        )
    except WritesBlockedError as exc:
        # The system write-guard is closed (health/maintenance lock). Routing a
        # governance-bearing intent stages a proposal and appends a session-log
        # turn — both are governed writes. Reject cleanly with the same
        # structured/retryable 409 the body-edit paths use, rather than letting
        # the WritesBlockedError surface as a 500 (#2188).
        raise _writeguard_blocked_http(exc) from exc
    return GovernanceHandoffRef(
        intent_id=pending.intent_id,
        action_type=pending.action_type.value,
    )


def _handoff_response(ref: GovernanceHandoffRef) -> JSONResponse:
    """Render a governance handoff reference as a structured 409 body."""
    return JSONResponse(status_code=409, content=ref.model_dump())


def _writeguard_blocked_http(exc: WritesBlockedError) -> HTTPException:
    """Translate a closed write-guard into a structured, retryable 409.

    Mirrors the companion/capture boundary translation
    (``app/api/routes/capture.py``, ``app/api/routes/companion.py``): a blocked
    write is a transient health-gate state, so the body carries
    ``error``/``state``/``message``/``reason`` rather than a flat string. A
    client can distinguish this retryable block from a permanent rejection (e.g.
    a 422 governance-bearing mutation) by the structured ``error`` discriminator.
    """
    return HTTPException(
        status_code=409,
        detail={
            "error": "writeguard_blocked",
            "state": "blocked",
            "message": str(exc),
            "reason": exc.reason,
        },
    )


def _draft_unknown_classification_case(
    *,
    vault_root: Path,
    utterance: str,
    classification: IntentClassification,
) -> None:
    """Draft an UNKNOWN classification as an eval-case candidate (KERNEL-15, #2777).

    Best-effort: a blocked write-state or any other failure here must never
    break the UNKNOWN re-ask response it accompanies, so every exception is
    caught and logged, never re-raised.
    """
    try:
        from app.eval.failure_capture import draft_unknown_classification_case

        draft_unknown_classification_case(
            vault_root=vault_root,
            utterance=utterance,
            surface="canvas",
            rationale=classification.rationale,
            trace_id=classification.trace_id,
        )
    except Exception:
        logger.exception("coauthor failure-to-eval draft failed for UNKNOWN classification")


@router.post("/sessions/{session_id}/coauthor", response_model=CoAuthorResponse)
def coauthor(session_id: str, req: CoAuthorRequest) -> CoAuthorResponse | JSONResponse:
    _require_canvas()
    session = _sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")

    vault_root = _session_vault_root_or_picker(session)
    if isinstance(vault_root, JSONResponse):
        return vault_root
    current_body = _note_body(session.note_path)

    # -----------------------------------------------------------------------
    # Intent classification (Phase 4): classify the *intent* before generation.
    #
    # The classification is a typed Product judgment validated at the boundary:
    # an unavailable provider or an invalid/uncertain judgment yields the
    # explicit ``UNKNOWN`` class, which lands read-only with a re-ask
    # affordance below. Only a schema-validated classification can route to a
    # mutation-capable path.
    # -----------------------------------------------------------------------
    classifier = IntentClassifierCognition(judgment_client=_intent_classifier_judgment_client())
    classification = classifier.classify(intent=req.intent)

    if classification.intent_class is IntentClass.UNKNOWN:
        # Explicit UNKNOWN landing surface: degrade to read-only handling plus
        # a re-ask affordance. Never fall through to generate-and-apply — the
        # silent CO_AUTHORING failure default is gone (audit invariant I-A2).
        # The classifier already logged the degradation reason; record the
        # landing here so the re-ask rate is observable per session.
        logger.info(
            "coauthor intent landed UNKNOWN (session=%s): %s",
            session_id,
            classification.rationale or "no rationale",
        )
        _draft_unknown_classification_case(
            vault_root=vault_root,
            utterance=req.intent,
            classification=classification,
        )
        return JSONResponse(
            status_code=200,
            content=UnknownIntentReask(session_id=session_id).model_dump(),
        )

    if classification.classified and classification.intent_class is IntentClass.GOVERNANCE_BEARING:
        # Governance-bearing intent detected at the intent level — do NOT
        # generate a body; route straight to the gated Panel pipeline with the
        # classified action_type. The note is never touched.
        action_type = classification.action_type or GovernanceActionType.FRONTMATTER_UPDATE
        return _handoff_response(
            _route_governance_bearing(
                session,
                vault_root,
                action_type,
                original_request=req.intent,
                classification=classification,
            )
        )

    if classification.classified and classification.intent_class is IntentClass.EXPLORATORY:
        # Exploratory intent is read-only: no generation, no write, note unchanged.
        # Per HYBRID_CHAT_INTEGRATION_SCHEMA.md :: Intent Classes, exploratory
        # intent "does not itself authorize durable mutation".
        return JSONResponse(
            status_code=200,
            content=ExploratoryResponse(session_id=session_id).model_dump(),
        )

    if not (classification.classified and classification.intent_class is IntentClass.CO_AUTHORING):
        # Structural guard (I-A2): the generate-and-apply path is an explicit
        # CO_AUTHORING match, never a positional else-branch. A new IntentClass
        # member or a reordered ladder must fail loud here instead of falling
        # through to body mutation.
        logger.error(
            "coauthor routing ladder fell through without a validated CO_AUTHORING class "
            "(intent_class=%s classified=%s)",
            classification.intent_class,
            classification.classified,
        )
        raise HTTPException(status_code=500, detail="intent routing error")

    # Schema-validated CO_AUTHORING — proceed to the generate-and-apply path.
    cognition = CoAuthoringCognition(facade_factory=_coauthor_facade_factory)
    try:
        generated = cognition.generate_body(
            intent=req.intent,
            current_body=current_body,
        )
    except GovernanceBearingMutationError:
        # Defense in depth: generation produced a frontmatter/governance-bearing
        # body (the intent-path classifier is the primary gate; this backstop
        # fires when a CO_AUTHORING-classified or degraded generation slips
        # frontmatter through). Route with the default FRONTMATTER_UPDATE; the
        # payload carries at least the original request text (no classified
        # fields exist on this path).
        return _handoff_response(
            _route_governance_bearing(session, vault_root, original_request=req.intent)
        )
    except CoAuthoringUnavailableError as exc:
        # No edit-capable provider produced a usable body (mock/degraded
        # backend or failed run). Leave the note unchanged; do not write
        # diagnostic text into the body.
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    change_summary = req.change_summary or f"co-authored: {req.intent.strip()}"
    body_before = current_body
    log_writer = SessionLogWriter(vault_root=vault_root)
    writer = CanvasWriter(vault_root=vault_root, log_writer=log_writer)
    try:
        writer.apply_edit(
            session,
            generated.body,
            change_summary,
            user_prompt=req.intent,
        )
    except WritesBlockedError as exc:
        # The system write-guard is closed (health/maintenance lock). The
        # co-authoring body edit is a governed write — reject it cleanly with a
        # structured/retryable 409 and leave the note untouched (#1961).
        raise _writeguard_blocked_http(exc) from exc
    except GovernanceBearingMutationError:
        # Defense in depth: the writer caught a governance-bearing body the
        # cognition let through. Route with default FRONTMATTER_UPDATE; the
        # payload carries at least the original request text.
        return _handoff_response(
            _route_governance_bearing(session, vault_root, original_request=req.intent)
        )

    body_after = _note_body(session.note_path)
    _edit_history.setdefault(session_id, []).append(
        _AppliedBodyEdit(
            edit_id=str(uuid4()),
            body_before=body_before,
            body_after=body_after,
            change_summary=change_summary,
        )
    )
    _capture_leave_point_for_session(
        session,
        source_kind="canvas_session",
        capture_reason="artifact_interaction",
    )
    return CoAuthorResponse(
        session_id=session_id,
        applied_body=body_after,
        change_summary=change_summary,
        generated=generated.generated,
    )


@router.delete("/sessions/{session_id}/edits/last", response_model=UndoResponse)
def undo_last_edit(session_id: str) -> UndoResponse | JSONResponse:
    _require_canvas()
    session = _sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    vault_root = _session_vault_root_or_picker(session)
    if isinstance(vault_root, JSONResponse):
        return vault_root

    edits = _edit_history.setdefault(session_id, [])
    if not edits:
        raise HTTPException(status_code=409, detail="No undoable Canvas body edit")

    latest = edits[-1]
    current_body = _note_body(session.note_path)
    if current_body != latest.body_after:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot undo last Canvas body edit: note body has diverged since "
                "the assistant edit was applied"
            ),
        )

    log_writer = SessionLogWriter(vault_root=vault_root)
    writer = CanvasWriter(vault_root=vault_root, log_writer=log_writer)
    undo_id = str(uuid4())
    try:
        writer.apply_edit(
            session,
            latest.body_before,
            f"[undo:{undo_id}] reverted edit:{latest.edit_id}",
        )
    except WritesBlockedError as exc:
        raise _writeguard_blocked_http(exc) from exc
    except GovernanceBearingMutationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    edits.pop()
    _undone_history.setdefault(session_id, []).append(latest)
    return UndoResponse(
        session_id=session_id,
        ok=True,
        undo_id=undo_id,
        original_edit_id=latest.edit_id,
    )


@router.post("/sessions/{session_id}/governance", response_model=GovernanceResponse)
def governance_action(session_id: str, req: GovernanceRequest) -> GovernanceResponse | JSONResponse:
    _require_canvas()
    session = _sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    vault_root = _session_vault_root_or_picker(session)
    if isinstance(vault_root, JSONResponse):
        return vault_root
    try:
        action_type = GovernanceActionType(req.action_type)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown action_type: {req.action_type!r}")
    log_writer = SessionLogWriter(vault_root=vault_root)
    safe_note_path = str(session.note_path.relative_to(vault_root))
    identity = resolve_note_artifact_identity(
        artifact_path=session.note_path,
        vault_root=vault_root,
        safe_note_path=safe_note_path,
    )
    if identity.artifact_id is None:
        raise HTTPException(status_code=409, detail="artifact identity unresolved")
    artifact_id = identity.artifact_id
    pipeline = CanvasPanelPipeline(
        proposal_store=_panel_proposal_store,
        artifact_id=artifact_id,
        note_path=safe_note_path,
    )
    gov = GovernanceRouter(panel_pipeline=pipeline, session_log_writer=log_writer)
    try:
        pending = gov.request_governance_action(session, action_type, req.payload)
    except WritesBlockedError as exc:
        # Direct governance endpoint: a closed write-guard must surface the same
        # structured/retryable 409 as the body-edit paths, not a 500 (#2188).
        raise _writeguard_blocked_http(exc) from exc
    return GovernanceResponse(
        intent_id=pending.intent_id,
        session_id=pending.session_id,
        artifact_id=artifact_id,
        action_type=pending.action_type.value,
    )


@router.delete("/sessions/{session_id}", response_model=CloseResponse)
def close_session(session_id: str, total_summary: str = "session closed") -> CloseResponse | JSONResponse:
    _require_canvas()
    session = _sessions.pop(session_id, None)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id!r} not found")
    vault_root = _session_vault_root_or_picker(session)
    if isinstance(vault_root, JSONResponse):
        _sessions[session_id] = session
        return vault_root
    _edit_history.pop(session_id, None)
    _undone_history.pop(session_id, None)
    log_writer = SessionLogWriter(vault_root=vault_root)
    log_writer.close_session(session, total_summary)
    _capture_leave_point_for_session(
        session,
        source_kind="session_end",
        capture_reason="session_end",
    )
    return CloseResponse(session_id=session_id, log_path=str(session.log_path))


__all__ = ["router"]
