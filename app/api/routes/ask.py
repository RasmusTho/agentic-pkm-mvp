from __future__ import annotations

import time
import re
import os
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, Field

from app.agents.ask.graph import run_ask_graph
from app.api.request_active_context import (
    reject_carrier_on_legacy_read,
    require_scoped_read_context,
)
from app.api.compatibility_mutation import (
    compatibility_write_target_window,
    seal_vault_mutation,
    seals_write_window_inside,
)
from app.api.routes.vault_resolution import (
    NoSelectedVaultError,
    SelectedVaultUninitializedError,
    compatibility_selection_window,
    compatibility_vault_root,
)
from app.config.paths import VaultRootMisconfiguredError
from app.instance.context_bound_read import ContextBoundReadError, context_bound_effect_window
from app.instance.context_settings import IncompatibleBindingSettingsError, resolve_context_settings
from app.instance.vault_registry import VaultRegistryStore
from app.agents.ask.utils import get_ask_settings
from app.components.llm.fabric import LLMBackendTimeout
from app.reasoning.provider import ReasoningModelNotConfigured
from app.events.models import new_trace_id
from app.observability.status_service import record_ask_error, record_ask_query
from app.agents.ask.orientation import is_return_orientation_question
from app.retrieval.capability import RetrievalIndexReadiness, warm_retrieval_cache
from app.tts.config import load_tts_config
from app.tts.planning import build_tts_plan
from app.tts.service import synthesize_tts
from app.voice.transcription import transcribe_voice_audio
from app.chat.voice_session import VoiceSessionContextLost, VoiceSessions
from app.vault.active_context_v1 import ActiveContextSetV1

_HYBRID_WARMED = False
_VOICE_SESSIONS: dict[Path, VoiceSessions] = {}


def _voice_sessions_for_selected_vault() -> VoiceSessions | None:
    try:
        root = compatibility_vault_root(require_initialized=True)
    except (NoSelectedVaultError, SelectedVaultUninitializedError, VaultRootMisconfiguredError):
        return None
    service = _VOICE_SESSIONS.get(root)
    if service is None:
        service = VoiceSessions(root)
        _VOICE_SESSIONS[root] = service
    return service


def _ensure_retrieval_ready() -> RetrievalIndexReadiness:
    """Warm retrieval through its public capability boundary.

    The route does not inspect a cache-through store or decide readiness from
    an unscoped row list. Retrieval owns both warm-up and the index-owner
    readiness result.
    """
    global _HYBRID_WARMED
    readiness = warm_retrieval_cache()
    if readiness.state != "unavailable":
        _HYBRID_WARMED = True
    return readiness


def _ensure_hybrid_store_loaded() -> RetrievalIndexReadiness:
    """Compatibility shim for callers that used the old helper name."""

    return _ensure_retrieval_ready()

router = APIRouter()

# A voice turn is a query, not a recording. Keep the limit deliberately small
# and reject it before handing bytes to the shared ASR engine.
VOICE_ASK_MAX_AUDIO_BYTES = 5 * 1024 * 1024
VOICE_ASK_ACCEPTED_CONTENT_TYPES = {
    "audio/wav", "audio/x-wav", "audio/wave", "audio/m4a", "audio/mp4",
    "audio/webm", "audio/ogg", "application/ogg",
}
VOICE_ASK_SUFFIX_BY_CONTENT_TYPE = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/m4a": ".m4a",
    "audio/mp4": ".mp4",
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",
}


class AskRequest(BaseModel):
    question: str = Field(validation_alias=AliasChoices("question", "query"))
    zone_strategy: str | None = "default"
    # The caller's active scope for this turn (#2921). This is the production binding that
    # activates the scope prefilter; omitted, the ambient `ASK_DOMAIN_SCOPE` process default
    # applies and behaviour is unchanged. Binding context is not granting access: cross-scope
    # admission remains a governed CrossScopeFlow decision (#2314), which no scope string can
    # substitute for.
    #
    # TRANSITIONAL SURFACE. Owned by MVR-05B (#3860). MVR-03 (#3857) has since landed and
    # deliberately did NOT absorb this field -- ruling recorded here so the marker is not left
    # naming a resolved issue as its resolver:
    #
    #   MVR-03 removed the *reason* this field exists. #2921 chose the request context because
    #   `ActiveContextResolver` returned scope status `unknown` ("Scope is not resolved by the
    #   current active-vault runtime"), so binding retrieval to WSP would have left the prefilter
    #   dormant. `app/vault/active_context_v1.py` + `app/instance/active_context_service.py` now
    #   resolve a KNOWN server-derived scope (canonical `"default"` until the WSP context policy
    #   declares narrower), and the selection endpoints reject client-authored scope outright.
    #
    #   MVR-03 did not replace this field, because its own contract keeps production HTTP carrier
    #   propagation sealed until MVR-05B: "This slice owns store/auth semantics; MVR-05B owns the
    #   production header dependency and call-site test." Rebinding /api/ask here would breach
    #   that seal and ship an unproven request path.
    #
    # When #3860 lands, replace this with the server-derived scope read off the immutable
    # selection snapshot resolved from `X-Active-Context-Session` / `X-Active-Context-Override`
    # -- the threading below `run_ask_graph` is unaffected, and the PRECEDENCE HAZARD below goes
    # away structurally because the scope stops being client-supplied.
    #
    # PRECEDENCE HAZARD, stated honestly: this binding REPLACES `ASK_DOMAIN_SCOPE` rather than
    # narrowing within it. It narrows only relative to the UNSCOPED default. No deployment
    # artifact in this repo sets `ASK_DOMAIN_SCOPE`, and this route has no authentication of its
    # own, so if a deployment ever sets that variable as a containment control this precedence
    # must become intersecting (env scope as a ceiling). Pinned by
    # tests/retrieval/test_active_scope_request_binding.py::test_request_scope_overrides_ambient_env_scope
    # and documented in RUNTIME_SCOPE_PREFILTER_AND_ENVELOPE.md :: Activation in Production.
    scope: str | None = None


class AskSource(BaseModel):
    uuid: str
    title: str
    origin: str
    plane: str
    zone: str | None = None
    path: str | None = None
    orientation: Literal["active", "waiting", "supporting", "background", "unknown"] = "unknown"
    orientation_provenance: dict[str, str] = Field(default_factory=dict)
    orientation_degradation: str | None = None
    evidence_role: str | None = None


class RecallAttribution(BaseModel):
    """Structured provenance for a memory the ASK answer recalled (#1972)."""

    memory_id: str
    title: str
    why_now: str
    receipt_id: str


class AskResponse(BaseModel):
    answer: str
    sources: list[AskSource]
    latency_ms: int
    llm_route: dict[str, Any] | None = None
    # Treatment A: the attribution footer lives in `answer`; this is the same
    # provenance in structured form (keyed to the recall receipt). None when recall
    # did not fire.
    recalled: list[RecallAttribution] | None = None
    # Expansion Activation Gate (#2026): receipt id for an admitted ASK answer
    # synthesis plus the grounded sources the gate admitted into it. None/empty
    # when the gate blocked synthesis and the literal snippet was served.
    synthesis_receipt_id: str | None = None
    synthesis_source_ids: list[str] | None = None


class VoiceAskResponse(BaseModel):
    """One client-agnostic, read-only voice ASK turn (VOICE-01)."""

    transcript: str
    detected_language: str
    answer: str
    sources: list[AskSource]
    speech_plan: dict[str, Any]
    audio_url: str | None = None
    degraded: bool = False
    reason: str | None = None
    session_id: str | None = None
    # Logging is best effort (INV-VOICE-A). This marker survives a simultaneous
    # TTS degradation so an answer never implies an unobserved durable write.
    session_error: str | None = None
    trace_id: str


def _looks_like_decodable_audio(audio: bytes) -> bool:
    """Cheap container validation before ASR; the engine handles actual decode."""

    return (
        audio.startswith(b"RIFF") and audio[8:12] == b"WAVE"
    ) or audio.startswith(b"OggS") or audio.startswith(b"\x1aE\xdf\xa3") or audio[4:8] == b"ftyp"


def _capture_intent_suggestion(transcript: str) -> str | None:
    """Surface obvious capture wording without granting this read route write power.

    This is intentionally only a suggestion classifier.  It never imports a
    capture/write adapter, so a classifier error or false positive cannot
    mutate the vault.  A richer model classifier may replace it without
    changing that deterministic authority boundary.
    """

    normalized = transcript.strip().casefold()
    # Only an imperative at the start of the utterance is a capture request.
    # Retrieval questions may legitimately quote or discuss capture wording.
    if re.match(r"(?:remember|add|save|spara|kom ihåg)\b", normalized):
        return "That sounds like something to capture — use the capture surface to save it."
    return None


def _to_source(hit: Any) -> AskSource:
    raw: dict[str, Any]
    if hasattr(hit, "model_dump"):
        raw = hit.model_dump()
    elif isinstance(hit, dict):
        raw = hit
    else:
        raw = {}
    payload = raw.get("payload") or {}
    origin = str(payload.get("origin") or "vault")
    plane = str(payload.get("plane") or origin)
    path = raw.get("source_ref") or payload.get("source_ref") or raw.get("path")
    title = payload.get("title") or raw.get("title") or ""
    # Zone is derived, not read from stored artifact payload
    zone = None
    return AskSource(
        uuid=str(raw.get("id") or raw.get("doc_id") or raw.get("object_id") or payload.get("uuid") or ""),
        title=str(title),
        origin=origin,
        plane=plane,
        zone=zone,
        path=str(path) if path else None,
        orientation=raw.get("orientation") or "unknown",
        orientation_provenance=dict(raw.get("orientation_provenance") or {}),
        orientation_degradation=raw.get("orientation_degradation"),
        evidence_role=payload.get("evidence_role"),
    )


_is_return_orientation_question = is_return_orientation_question


@router.post(
    "/ask",
    response_model=AskResponse,
    dependencies=[Depends(reject_carrier_on_legacy_read)],
)
def ask(
    req: AskRequest,
    request: Request,
) -> AskResponse:
    """Legacy compatibility read; migrated clients use ``/ask/scoped``."""

    return _run_ask(req, request, active_scope=req.scope, active_context=None)


@router.post("/ask/scoped", response_model=AskResponse)
def ask_scoped(
    req: AskRequest,
    request: Request,
    context: ActiveContextSetV1 = Depends(require_scoped_read_context),
) -> AskResponse | JSONResponse:
    """Carrier-bound ASK read for migrated multi-vault clients."""

    registry_path = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
    if not registry_path:
        raise HTTPException(status_code=503, detail="instance registry is not bound on this process")
    try:
        with context_bound_effect_window(
            context,
            registry_store=VaultRegistryStore(Path(registry_path).expanduser().resolve(strict=False)),
        ):
            settings = resolve_context_settings(
                context,
                registry_store=VaultRegistryStore(Path(registry_path).expanduser().resolve(strict=False)),
            )
            response = _run_ask(
                req,
                request,
                active_scope=context.scope,
                active_context=context,
                settings_bundle_digest=settings.cache_bundle_digest,
                ask_settings=settings.ask_settings,
                retrieval_tuning=settings.retrieval_tuning,
                llm_routing=settings.llm_routing,
            )
            # Serialize while the effect lease is still held. Response-model
            # serialization after this block would create a stale-data
            # publication gap during revoke/relocation.
            return JSONResponse(content=response.model_dump(mode="json"))
    except IncompatibleBindingSettingsError as exc:
        # The whole request fails before any read, cache fill, model call or
        # retrieval; no binding's settings are chosen by iteration order.
        raise HTTPException(status_code=409, detail="incompatible_binding_settings") from exc
    except ContextBoundReadError as exc:
        raise HTTPException(status_code=409, detail="active_context_read_unavailable") from exc


def _run_ask(
    req: AskRequest,
    request: Request,
    *,
    active_scope: str | None,
    active_context: ActiveContextSetV1 | None,
    settings_bundle_digest: str | None = None,
    ask_settings=None,
    retrieval_tuning=None,
    llm_routing=None,
) -> AskResponse:
    start = time.perf_counter()
    ask_settings = ask_settings or get_ask_settings()
    trace_id = getattr(request.state, "trace_id", None) or request.headers.get("x-trace-id") or new_trace_id()
    if not _HYBRID_WARMED:
        readiness = _ensure_retrieval_ready()
        if readiness.state == "unavailable":
            record_ask_error()
            raise HTTPException(
                status_code=503,
                detail={"error": "index_unavailable", "trace_id": trace_id},
            )
    try:
        graph_kwargs = {
            "ask_settings": ask_settings,
            "active_scope": active_scope,
        }
        if active_context is not None:
            graph_kwargs["active_context"] = active_context
        if settings_bundle_digest is not None:
            graph_kwargs["settings_bundle_digest"] = settings_bundle_digest
        if retrieval_tuning is not None:
            graph_kwargs["retrieval_tuning"] = retrieval_tuning
        if llm_routing is not None:
            graph_kwargs["llm_routing"] = llm_routing
        state = run_ask_graph(req.question, trace_id=trace_id, **graph_kwargs)
    except LLMBackendTimeout as exc:
        record_ask_error()
        raise HTTPException(
            status_code=504,
            detail={
                "error": "llm_backend_timeout",
                "provider": exc.provider,
                "timeout_seconds": exc.timeout_seconds,
                "trace_id": trace_id,
                "message": str(exc),
            },
        ) from exc
    except ReasoningModelNotConfigured as exc:
        record_ask_error()
        raise HTTPException(
            status_code=503,
            detail={
                "error": "ask_model_not_configured",
                "trace_id": trace_id,
                "message": str(exc),
            },
        ) from exc
    except Exception:
        record_ask_error()
        raise
    answer_text = state.answer or "No results found."
    top_hits = state.hits
    latency_ms = int((time.perf_counter() - start) * 1000)
    record_ask_query(float(latency_ms))
    sources = [_to_source(hit) for hit in top_hits]
    recalled = [
        RecallAttribution(
            memory_id=exp.artifact_id,
            title=exp.title or "",
            why_now=exp.why_now or "",
            receipt_id=exp.receipt_reference or "",
        )
        for exp in (getattr(state, "recalled", None) or [])
        if exp.receipt_reference
    ]
    synthesis_source_ids = list(getattr(state, "synthesis_source_ids", None) or [])
    return AskResponse(
        answer=answer_text,
        sources=sources,
        latency_ms=latency_ms,
        llm_route=getattr(state, "llm_route", None),
        recalled=recalled or None,
        synthesis_receipt_id=getattr(state, "synthesis_receipt_id", None),
        synthesis_source_ids=synthesis_source_ids or None,
    )


@router.post(
    "/ask/voice",
    response_model=VoiceAskResponse,
    dependencies=[Depends(seal_vault_mutation)],
)
@seals_write_window_inside
async def ask_voice(
    request: Request,
    audio: UploadFile = File(...),
    session_id: str | None = Form(None),
    zone_strategy: str | None = Form("default"),
    # Same per-request active-scope binding as `/api/ask` (#2921); a voice turn must not be a
    # scope-isolation hole just because it arrives as form data.
    scope: str | None = Form(None),
    end_session: bool = Form(False),
) -> VoiceAskResponse | JSONResponse:
    """Turn transient client audio into a grounded, optionally spoken answer.

    Shared ASR, ASK, and the derived TTS cache retain their read-only seams.
    Only the mechanical chat-session transcript may write the selected vault.
    """

    trace_id = getattr(request.state, "trace_id", None) or request.headers.get("x-trace-id") or new_trace_id()
    content_type = (audio.content_type or "").split(";", 1)[0].casefold()
    if content_type and content_type not in VOICE_ASK_ACCEPTED_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail={"error": "audio_undecodable", "trace_id": trace_id})
    audio_bytes = await audio.read()
    if len(audio_bytes) > VOICE_ASK_MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail={"error": "audio_too_large", "trace_id": trace_id})
    if not _looks_like_decodable_audio(audio_bytes):
        raise HTTPException(status_code=415, detail={"error": "audio_undecodable", "trace_id": trace_id})

    try:
        # The validated MIME type, not an optional client filename, governs
        # decoding. Browser FormData blobs commonly arrive as a generic name.
        suffix = VOICE_ASK_SUFFIX_BY_CONTENT_TYPE.get(content_type, ".wav")
        transcription = transcribe_voice_audio(audio_bytes, suffix=suffix)
    except Exception as exc:
        # Do not invent an answer when the local-only engine is unavailable.
        raise HTTPException(status_code=503, detail={"error": "stt_unavailable", "trace_id": trace_id}) from exc

    transcript = str(transcription.get("text") or "").strip()
    detected_language = str(transcription.get("language") or "unknown")
    if not transcript:
        raise HTTPException(status_code=503, detail={"error": "stt_unavailable", "trace_id": trace_id})

    suggestion = _capture_intent_suggestion(transcript)
    if suggestion is not None:
        plan = build_tts_plan(text=suggestion, config=load_tts_config(), language=detected_language)
        return VoiceAskResponse(
            transcript=transcript,
            detected_language=detected_language,
            answer=suggestion,
            sources=[],
            speech_plan=plan,
            session_id=session_id,
            trace_id=trace_id,
            degraded=True,
            reason="capture_intent_surfaced",
        )

    # Direct Python callers can omit FastAPI's Form defaults. A scope binds
    # context only when it is an actual supplied string.
    request_scope = scope.strip() if isinstance(scope, str) else None
    voice_scope = request_scope or os.getenv("ASK_DOMAIN_SCOPE", "").strip() or None
    # The synchronous selection endpoint runs in a worker thread. Pin its
    # actual manager selection through retrieval and transcript publication.
    # Release before derived TTS work so speech cannot hold the selector.
    # Lock order matches /vault/select: selection lock first, then the shared
    # compatibility write window (the router seal does not hold it here).
    with compatibility_selection_window(), compatibility_write_target_window(request):
        sessions = _voice_sessions_for_selected_vault()
        question = transcript
        if session_id is not None and sessions is None:
            raise HTTPException(
                status_code=409,
                detail={"error": "voice_session_context_lost", "trace_id": trace_id},
            )
        if sessions is not None:
            try:
                question = sessions.question(transcript, session_id=session_id, scope=voice_scope)
            except VoiceSessionContextLost as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "voice_session_context_lost", "trace_id": trace_id},
                ) from exc

        try:
            readiness = None
            if not _HYBRID_WARMED:
                readiness = _ensure_retrieval_ready()
            if readiness is not None and readiness.state == "unavailable":
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "index_unavailable",
                        "message": "Grounded ASK is temporarily unavailable.",
                        "transcript": transcript,
                        "detected_language": detected_language,
                        "session_id": session_id,
                        "trace_id": trace_id,
                    },
                )
            state = run_ask_graph(
                question,
                trace_id=trace_id,
                ask_settings=get_ask_settings(),
                active_scope=voice_scope,
            )
        except Exception:
            # The heard text is still useful, but no ungrounded substitute answer is.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "ask_unavailable",
                    "message": "Grounded ASK is temporarily unavailable.",
                    "transcript": transcript,
                    "detected_language": detected_language,
                    "session_id": session_id,
                    "trace_id": trace_id,
                },
            )

        answer_text = state.answer or "No results found."
        sources = [_to_source(hit) for hit in state.hits]
        session_error = "session_transcript_unavailable"
        if sessions is not None:
            session_id, session_error = sessions.record(
                session_id=session_id,
                scope=voice_scope,
                question=transcript,
                answer=answer_text,
                citations=[source.model_dump(mode="json") for source in sources],
                end_session=end_session is True,
            )
    config = load_tts_config()
    plan = build_tts_plan(text=answer_text, config=config, language=detected_language)
    if not config.enabled:
        return VoiceAskResponse(
            transcript=transcript,
            detected_language=detected_language,
            answer=answer_text,
            sources=sources,
            speech_plan=plan,
            session_id=session_id,
            session_error=session_error,
            trace_id=trace_id,
            degraded=True,
            reason="tts_unavailable",
        )
    result = synthesize_tts(text=answer_text, config=config, language=detected_language)
    if not bool(result.get("ok")):
        return VoiceAskResponse(
            transcript=transcript,
            detected_language=detected_language,
            answer=answer_text,
            sources=sources,
            speech_plan=plan,
            session_id=session_id,
            session_error=session_error,
            trace_id=trace_id,
            degraded=True,
            reason="tts_unavailable",
        )
    return VoiceAskResponse(
        transcript=transcript,
        detected_language=detected_language,
        answer=answer_text,
        sources=sources,
        speech_plan=plan,
        audio_url=str(result.get("audio_url") or plan["audio_url"]),
        session_id=session_id,
        session_error=session_error,
        trace_id=trace_id,
        degraded=session_error is not None,
        reason=session_error,
    )


__all__ = ["router", "AskRequest", "AskResponse", "RecallAttribution", "VoiceAskResponse"]
