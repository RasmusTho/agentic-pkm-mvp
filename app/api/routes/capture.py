"""Governed capture append to the vault inbox (SEP-08a, issue #1790).

``POST /api/companion/capture`` is the bounded capture action: friction-free
intake of "things I need to take care of" as a commitment to future-self
appended to the vault inbox note. A capture is plain vault intake — never an
app-owned task: the contract carries no due dates, no app-managed task
states, no reminders (``companion-ui/docs/SYSTEM_ENTRY_POINT_SPEC.md``
§Resolved Q17). Captured material resurfaces later only by relevance, like
any vault material.

The action rides the existing governed machinery — no parallel write path:

- **policy** — ``WriteGuard`` gates the bounded action
  (``companion.capture.append``); blocked states are explicit 409s, mirroring
  the vault-browser queue-review action.
- **validation** — an explicit schema (``extra="forbid"``) plus a non-empty
  text check; a capture is never silently dropped, and due-date/task-state
  fields are rejected at the schema boundary.
- **deterministic writer** — ``app.knowledge.write_ops.append_note_relative``
  performs the append and returns the runtime ``WriteReceipt``; the
  acknowledgement surfaces that receipt verbatim and is never fabricated by
  the endpoint.
- **event pipeline** — a ``capture.inbox.appended`` outbox event records the
  applied append (JSONL audit log plus DB outbox mirror, same pattern as the
  Panel confirmation service). For governed writes this event carries the
  AuthorityReceipt and is required before returning a success acknowledgement.
  The payload is metadata-only; the captured text itself is durable in the
  vault, not duplicated into event logs.

vault-inbox note convention (reused from existing repo conventions):

- the inbox directory resolves via ``app.vault.paths.get_vault_inbox_dir_rel``
  (env ``VAULT_INBOX_DIR_REL`` → ``system-settings.yaml paths.inbox_dir_rel``
  → ``vault.layout.md inbox_folder``);
- captures land in ``<inbox_dir_rel>/inbox.md``; ``VAULT_CAPTURE_NOTE_REL``
  overrides the note path (mirrors ``VAULT_CHANGE_LOG_NOTE_REL`` in
  ``app/services/inbox.py``);
- entries reuse the timestamped-bullet line convention from
  ``app/services/inbox.py`` — ``- [<utc-iso>] <text>`` with two-space
  continuation lines for multi-line captures. Deliberately *not* ``- [ ]``
  checkbox syntax: a capture is not a task.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.routes.ingest_binding import ingest_binding_status
from app.auth import agent_identity
from app.api.request_governed_write import governed_context_write, require_capture_context
from app.instance.context_bound_write import context_bound_write_window, require_selected_targets
from app.instance.context_bound_read import ContextBoundReadError, resolve_context_read_roots
from app.instance.vault_registry import VaultRegistryStore
from app.vault.active_context_v1 import ActiveContextSetV1
from app.governance.governed_write import InvalidDecisionTokenError
from app.api.compatibility_mutation import (
    reject_scoped_vault_mutation,
    require_compatibility_mutation,
    require_compatibility_write_root,
    seal_vault_mutation,
)
from app.api.routes.vault_resolution import compatibility_vault_root_or_selection_required
from app.events.models import new_trace_id
from app.events.provenance import EventProvenance
from app.events.schema import make_outbox_event
from app.governance.governed_write import (
    AuthorityReceipt,
    GovernedWriteAdapter,
    GovernedWriteGrant,
)
from app.agents.panel.parser import parse_panel as parse_panel_state
from app.agents.panel_agent.parser import find_panels, parse_panel as parse_panel_block
from app.components.llm.question_intent_classifier import TimeLimitedQuestionIntentClassifier
from app.knowledge.write_ops import append_note_relative
from app.outbox.events import INDEX_OUTBOX_PATH
from app.services.outbox import (
    EVENT_ID_FINGERPRINT,
    append_jsonl_outbox_event,
    coerce_outbox_event,
    derive_idempotency_key,
    write_outbox_event,
)


from app.vault import path_overlap
from app.vault.paths import get_vault_capture_note_rel, get_vault_sources_dir_rel
from app.write_guard import DEFAULT_WRITE_GUARD, WritesBlockedError
from app.standing_questions.registration import RegistrationProposalResult, propose_question_registration


def _configured_event_provenance() -> EventProvenance | None:
    from app.settings.runtime import get_settings_bundle

    return EventProvenance.from_bundle_getter(get_settings_bundle)

logger = logging.getLogger(__name__)
# MVR-05B3: every capture mutation carries the pre-05C seal. The legacy route's
# write target is proved to be the sole compatibility binding; the distinct
# ``/capture/compatibility`` route revalidates its migrated precondition instead.
router = APIRouter(
    prefix="/companion",
    tags=["companion"],
    dependencies=[Depends(seal_vault_mutation)],
)

CAPTURE_APPENDED_EVENT = "capture.inbox.appended"
_WRITE_GUARD_ACTION = "companion.capture.append"
_WRITE_CLASS = "vault_capture_append"
_EVENT_SOURCE = "companion.capture"
_STATE_OWNER = "knowledge"
_GOVERNED_WRITE_ADAPTER = GovernedWriteAdapter()

#: The longest a stored capture waits for the optional question check (#7202). A loaded
#: model answers in 1.5 to 3.2 s (DEV, 2027-01-01), a cold one took 142 s. The smallest
#: Companion gateway budget for a capture is 10 s.
QUESTION_CHECK_TIME_LIMIT_SECONDS = 5.0


class CaptureEventPersistenceError(RuntimeError):
    """Raised when governed capture accountability cannot be persisted."""


class CaptureRequest(BaseModel):
    """A capture is plain text intake.

    ``extra="forbid"`` keeps the contract honest: a due-date or task-state
    field is rejected explicitly (422) instead of being silently discarded.
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    target_binding_id: str | None = None


class CaptureResponse(BaseModel):
    """Runtime acknowledgement of a written capture.

    ``operation`` and ``adapter`` are surfaced verbatim from the deterministic
    writer's ``WriteReceipt``; ``note_path`` is the vault-relative inbox
    reference where the capture landed. The endpoint never fabricates an
    acknowledgement — this model is only built from an actual write receipt.

    ``ingest_warning`` is populated when the write itself succeeded but the
    watcher/worker are not confirmed bound to the vault the capture just
    landed in (#3119) — a vault selected/initialized through the Companion UI
    can silently diverge from the watcher/worker's independent boot-time
    binding, so a bare "written" acknowledgement would misrepresent whether
    the capture will ever be ingested/findable. ``None`` means the watcher is
    confirmed bound to this vault (or binding status could not meaningfully
    diverge, e.g. no watcher expected in this deployment).
    """

    outcome: Literal["written"] = "written"
    note_path: str
    operation: str
    adapter: str
    captured_at: str
    trace_id: str
    events_emitted: list[str] = Field(default_factory=list)
    governed_write: dict[str, Any] | None = None
    ingest_warning: str | None = None
    registration_state: Literal["proposal_pending", "not_qualified", "degraded", "unavailable"] = "not_qualified"
    registration_proposal_id: str | None = None


def _capture_note_rel(vault_root: Path) -> str:
    return get_vault_capture_note_rel(vault_root)


# Re-exported for route-level callers; path semantics are shared with runtime writers.
_nearest_existing_directory = path_overlap._nearest_existing_directory
_linux_mount_type = path_overlap._linux_mount_type
_linux_ext4_casefolded = path_overlap._linux_ext4_casefolded
_probe_case_insensitive_directory = path_overlap._probe_case_insensitive_directory
_filesystem_name_semantics = path_overlap._filesystem_name_semantics
_same_path_prefix = path_overlap._same_path_prefix
_path_is_within = path_overlap._path_is_within


def _capture_target_overlaps_sources(
    note_rel: str, sources_dir_rel: str, *, vault_root: Path
) -> bool:
    """Compare normalized paths, following symlinks and filesystem aliases."""
    return path_overlap.vault_paths_overlap(
        note_rel,
        sources_dir_rel,
        vault_root=vault_root,
    )

# Captured text is plain intake (#6674): it must never form an AI panel or a
# checked action that panel automation would read as a human confirmation.
# Markdown backslash escapes keep the visible text and break only the syntax.
_COMMENT_DELIMITER_RE = re.compile(r"%(?=%)")
# Possessive quantifiers and the run-start anchor keep matching linear (no
# backtracking over long ``#``/whitespace runs in caller-supplied text).
_PANEL_HEADING_RE = re.compile(
    r"(?<!#)#(#++)(?=\s*+ai-(?:instruktion|åtgärder|logg))", re.IGNORECASE
)
_CHECKBOX_RE = re.compile(r"(-\s*+)\[(?=[ xX]\])")
_INSTRUCTION_LABEL_RE = re.compile(r"^(\s*+(?:instruction|instruktion)):", re.IGNORECASE)
#: Ends an open panel section, so that the capture below it is not part of the panel.
_CAPTURE_HEADING = "## Captures"


def _inert_capture_line(line: str) -> str:
    line = _COMMENT_DELIMITER_RE.sub(lambda _match: "%\\", line)
    line = _PANEL_HEADING_RE.sub(
        lambda match: "#" + "\\#" * len(match.group(1)), line
    )
    line = _INSTRUCTION_LABEL_RE.sub(r"\1\\:", line)
    return _CHECKBOX_RE.sub(r"\1\\[", line)


def _compose_entry(text: str, captured_at: str) -> str:
    lines = [_inert_capture_line(line) for line in (text.splitlines() or [text])]
    first = f"- [{captured_at}] {lines[0]}"
    continuation = [f"  {line}" for line in lines[1:]]
    return "\n".join([first, *continuation]) + "\n"


def _panel_reading(markdown: str) -> tuple[Any, ...]:
    """What the two panel parsers read from a note."""

    state = parse_panel_state(markdown)
    panels = [parse_panel_block(panel.raw_block) for panel in find_panels(markdown)]
    return (
        state.instruction_text,
        state.actions,
        state.logs,
        [(panel.instruction, panel.actions) for panel in panels],
    )


def _ends_in_open_panel_section(markdown: str) -> bool:
    """Whether a line appended to the note would become part of an unfenced panel (#7166)."""

    return _panel_reading(markdown) != _panel_reading(f"{markdown}\n- appended")


def _compose_append_entry(
    note_rel: str, text: str, captured_at: str, *, vault_root: Path
) -> str:
    entry = _compose_entry(text, captured_at)
    note_path = (vault_root / note_rel).resolve()
    root = vault_root.resolve()
    try:
        note_path.relative_to(root)
    except ValueError:
        return entry
    if not note_path.exists():
        return entry
    existing = note_path.read_text(encoding="utf-8")
    if _ends_in_open_panel_section(existing):
        entry = f"\n{_CAPTURE_HEADING}\n\n{entry}"
    if existing and not existing.endswith("\n"):
        return "\n" + entry
    return entry


def _resolve_outbox_path() -> Path:
    env_path = os.getenv("INDEX_OUTBOX_PATH")
    if env_path:
        return Path(env_path)
    return Path(INDEX_OUTBOX_PATH)


def _governed_write_payload(
    grant: GovernedWriteGrant,
    authority_receipt: AuthorityReceipt,
) -> dict[str, Any]:
    return {
        "policy_decision": asdict(grant.policy_decision),
        "decision_token": asdict(grant.decision_token),
        "authority_receipt": asdict(authority_receipt),
    }


def _writeguard_blocked_detail(exc: WritesBlockedError) -> dict[str, Any]:
    return {
        "error": "writeguard_blocked",
        "state": "blocked",
        "message": str(exc),
        "reason": exc.reason,
    }


def _offer_question_registration_proposal(
    *, vault_root: Path, note_rel: str, trace_id: str
) -> RegistrationProposalResult | None:
    """Run proposal-only capture classification after the durable append.

    The capture and its AuthorityReceipt event are already durable here, so no
    failure of this optional pass may replace their acknowledgement: an error
    response makes the caller retry and store the text twice (#7190). Only a
    refused write authority is passed on, to be reported as ``unavailable``.
    """
    try:
        return propose_question_registration(
            capture_note_path=vault_root / note_rel,
            vault_root=vault_root,
            classifier=TimeLimitedQuestionIntentClassifier(
                time_limit_seconds=QUESTION_CHECK_TIME_LIMIT_SECONDS
            ),
            trace_id=trace_id,
        )
    except InvalidDecisionTokenError:
        raise
    except Exception:
        logger.warning("standing-question proposal pass degraded trace_id=%s", trace_id, exc_info=True)
        return None


def _emit_capture_event(payload: dict[str, Any], trace_id: str) -> list[str]:
    """Record the applied append on the event pipeline.

    JSONL audit log is the required local accountability sink. The DB outbox
    mirror is used when a pg backend is configured. At least one sink must
    persist the event before the endpoint acknowledges the governed write.
    """
    evt = make_outbox_event(
        event=CAPTURE_APPENDED_EVENT,
        source=_EVENT_SOURCE,
        payload=payload,
        trace_id=trace_id,
        event_provenance=_configured_event_provenance(),
    )
    emitted = False
    try:
        emitted = append_jsonl_outbox_event(
            _resolve_outbox_path(), evt, default_source=_EVENT_SOURCE
        )
    except Exception as exc:
        logger.warning(
            "capture event jsonl write failed trace_id=%s err=%s",
            trace_id,
            exc,
        )

    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    db_url = os.getenv("DATABASE_URL") or os.getenv("DB_DSN")
    if backend == "pg" or db_url:
        outbox_evt = coerce_outbox_event(evt, default_source=_EVENT_SOURCE)
        if outbox_evt is not None:
            try:
                stored_id = write_outbox_event(
                    outbox_evt,
                    idempotency_key=derive_idempotency_key(
                        outbox_evt.event, outbox_evt.event_id, EVENT_ID_FINGERPRINT
                    ),
                    producer="capture.appended",
                )
                emitted = emitted or bool(stored_id)
            except Exception as exc:
                logger.warning(
                    "capture event db outbox write failed trace_id=%s err=%s",
                    trace_id,
                    exc,
                )

    if not emitted:
        raise CaptureEventPersistenceError(
            "capture AuthorityReceipt was not persisted to any outbox sink"
        )

    return [CAPTURE_APPENDED_EVENT]


def _capture_to_inbox(
    req: CaptureRequest, request: Request, context: ActiveContextSetV1 | None = None,
    *, effect_check: Callable[[], None] | None = None,
) -> CaptureResponse | JSONResponse:
    """Append a capture to the vault inbox note through the governed pipeline."""
    trace_id = getattr(request.state, "trace_id", None) or new_trace_id()
    agent = agent_identity(request)
    if context is None:
        reject_scoped_vault_mutation(request)
        if req.target_binding_id is not None:
            raise HTTPException(status_code=409, detail="active_context_required")

    # Validation — never silently drop text: whitespace-only is an explicit,
    # named rejection (schema validation already rejected missing/empty text
    # and any due-date/task-state field).
    text = req.text.strip("\n").strip()
    if not text:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "empty_capture",
                "message": (
                    "Capture text must contain non-whitespace characters; "
                    "nothing was written."
                ),
            },
        )

    # Policy — preserve the legacy guard-first failure ordering. Blocked writes
    # must return writeguard_blocked before any vault binding or inbox lookup.
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed(_WRITE_GUARD_ACTION)
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail=_writeguard_blocked_detail(exc),
        ) from exc

    # vault-inbox note convention — resolution failures are explicit, the text is
    # never silently dropped.
    registry = None
    if context is not None:
        try:
            require_selected_targets(context, (req.target_binding_id or "",))
            registry = VaultRegistryStore(Path(os.environ["INSTANCE_VAULT_REGISTRY_PATH"]))
            roots = resolve_context_read_roots(context, registry_store=registry)
            vault_root = next(r.root for r in roots if r.vault_binding_id == req.target_binding_id)
            registration = registry.load().registrations[req.target_binding_id or ""]
            if registration.extensions.get("status") != "initialized":
                raise InvalidDecisionTokenError("write target is not initialized")
        except (InvalidDecisionTokenError, ContextBoundReadError) as exc:
            raise HTTPException(status_code=409, detail="active_context_write_unavailable") from exc
    else:
        vault_root = compatibility_vault_root_or_selection_required(require_initialized=True)
        if isinstance(vault_root, JSONResponse):
            return vault_root
        require_compatibility_write_root(request, vault_root)
        registry_path = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
        if registry_path:
            from app.api.routes.active_context_selection import build_selection_service, get_selection_store
            from app.auth import resolve_auth_subject
            registry = VaultRegistryStore(Path(registry_path))
            from app.instance.filesystem_identity import resolve_filesystem_root_identity, same_filesystem_root
            selected_identity = resolve_filesystem_root_identity(vault_root)
            matches = [registration.vault_binding_id for registration in registry.load().registrations.values()
                       if same_filesystem_root(resolve_filesystem_root_identity(registration.path), selected_identity)]
            if len(matches) != 1:
                raise HTTPException(status_code=409, detail="active_context_write_unavailable")
            vault_root = Path(registry.load().registrations[matches[0]].path).resolve()
            service = build_selection_service(get_selection_store())
            credential = request.headers.get("X-API-Key")
            derived = service.derive(resolve_auth_subject(request, credential), presented_credential=credential)
            context = service.resolve_compatibility_write_context(derived=derived, binding_id=matches[0],
                action=_WRITE_GUARD_ACTION, write_class=_WRITE_CLASS, required_permission="write").snapshot
            req = req.model_copy(update={"target_binding_id": matches[0]})
    try:
        note_rel = _capture_note_rel(vault_root)
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbox_convention_unresolved",
                "message": (
                    "The vault inbox note convention could not be resolved; "
                    f"nothing was written. {exc}"
                ),
            },
        ) from exc

    # The governed capture inbox is outside the sensor/acquisition archive.
    # Resolve the selected vault's configured Sources root before issuing any
    # authorization token, and fail closed when that authority is malformed.
    try:
        sources_dir_rel = get_vault_sources_dir_rel(vault_root)
        overlaps_sources = _capture_target_overlaps_sources(
            note_rel, sources_dir_rel, vault_root=vault_root
        )
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "sources_zone_unresolved",
                "message": (
                    "The vault Sources zone could not be resolved; "
                    f"nothing was written. {exc}"
                ),
            },
        ) from exc
    if overlaps_sources:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "capture_sources_overlap",
                "message": (
                    "The capture target overlaps the vault Sources zone; "
                    "nothing was written."
                ),
            },
        )

    # Policy — the governed-write adapter maps WriteGuard approval to a
    # DecisionToken before the state-owning writer mutates the vault.
    try:
        grant = _GOVERNED_WRITE_ADAPTER.issue_decision_token(
            write_guard=DEFAULT_WRITE_GUARD,
            action=_WRITE_GUARD_ACTION,
            write_class=_WRITE_CLASS,
            actor=_EVENT_SOURCE,
            resource=note_rel,
        )
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail=_writeguard_blocked_detail(exc),
        ) from exc

    if context is not None:
        try:
            grant = _GOVERNED_WRITE_ADAPTER.bind_context(
                grant, context=context, target_binding_id=req.target_binding_id or "",
            )
        except InvalidDecisionTokenError as exc:
            raise HTTPException(status_code=409, detail="active_context_write_unavailable") from exc

    # Deterministic writer — the governed append; its WriteReceipt is the
    # runtime acknowledgement.
    effect_window = (
        context_bound_write_window(
            context, target_binding_id=req.target_binding_id or "", token=grant.decision_token,
            registry_store=registry, action=_WRITE_GUARD_ACTION, write_class=_WRITE_CLASS,
            actor=_EVENT_SOURCE, resource=note_rel, effect_check=effect_check,
        ) if context is not None and registry is not None else nullcontext(vault_root)
    )
    try:
        with effect_window:
            captured_at = (
                datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
            receipt = append_note_relative(
                note_rel,
                _compose_append_entry(note_rel, text, captured_at, vault_root=vault_root),
                vault_root=vault_root,
            )
            authority_receipt = _GOVERNED_WRITE_ADAPTER.record_authority_receipt(
                decision_token=grant.decision_token,
                mutation_receipt=receipt,
                state_owner=_STATE_OWNER,
                trace_id=trace_id,
            )
            governed_write = _governed_write_payload(grant, authority_receipt)

            # Event pipeline — record the applied append (metadata only).
            try:
                events_emitted = _emit_capture_event(
                    {
                        "note_path": receipt.locator.path,
                        "operation": receipt.operation,
                        "adapter": receipt.adapter,
                        "captured_at": captured_at,
                        "decision_token_id": grant.decision_token.token_id,
                        "authority_receipt_id": authority_receipt.receipt_id,
                        "governed_write": governed_write,
                        **({"agent": agent.name} if agent is not None else {}),
                    },
                    trace_id=trace_id,
                )
            except CaptureEventPersistenceError as exc:
                raise HTTPException(
                    status_code=500,
                    detail={
                        "error": "authority_receipt_persistence_failed",
                        "state": "not_acknowledged",
                        "message": (
                            "The capture was written, but its AuthorityReceipt could "
                            "not be persisted; success acknowledgement was withheld."
                        ),
                        "trace_id": trace_id,
                    },
                ) from exc

            # Main append accountability is durable before optional cognition.
            # Its failure must not erase an already applied capture's receipt;
            # secondary same-note writes still hold this exact effect window.
            # Legacy direct producer calls have no ASGI app and retain full behavior.
            text_scope = getattr(getattr(request.scope.get('app'), 'state', None), 'activation_scope', 'full') == 'text-capture'
            secondary_refused = False
            try:
                registration = None if text_scope else _offer_question_registration_proposal(
                    vault_root=vault_root, note_rel=note_rel, trace_id=trace_id
                )
            except InvalidDecisionTokenError:
                # The main capture and its accountability are already durable.
                # A refused optional secondary effect cannot erase that truth.
                registration = None
                secondary_refused = True
            registration_state: Literal["proposal_pending", "not_qualified", "degraded", "unavailable"]
            if text_scope or secondary_refused:
                registration_state = 'unavailable'
            elif registration is None or not registration.classification.classified:
                registration_state = "degraded"
            elif registration.proposal_id is not None:
                registration_state = "proposal_pending"
            else:
                registration_state = "not_qualified"

    except (InvalidDecisionTokenError, ContextBoundReadError) as exc:
        raise HTTPException(status_code=409, detail="active_context_write_unavailable") from exc

    # Ingest-binding visibility (#3119) — the write above already succeeded;
    # this only decides whether to accompany "written" with a warning that the
    # watcher/worker are not confirmed bound to this vault. Never gates or
    # delays the write itself, and a check failure must not turn a successful
    # capture into an error response.
    ingest_warning: str | None = None
    try:
        binding = ingest_binding_status(selected_vault_path=str(vault_root))
        if binding.state in ("unbound", "diverged"):
            ingest_warning = binding.detail
    except Exception:
        logger.warning("ingest binding status check failed during capture", exc_info=True)

    return CaptureResponse(
        note_path=receipt.locator.path,
        operation=receipt.operation,
        adapter=receipt.adapter,
        captured_at=captured_at,
        trace_id=trace_id,
        events_emitted=events_emitted,
        governed_write=governed_write,
        ingest_warning=ingest_warning,
        registration_state=registration_state,
        registration_proposal_id=registration.proposal_id if registration else None,
    )


@router.post("/capture", response_model=CaptureResponse)
def capture_to_inbox(req: CaptureRequest, request: Request) -> CaptureResponse | JSONResponse:
    return _capture_to_inbox(req, request)


@router.post("/capture/scoped", response_model=CaptureResponse)
@governed_context_write
def capture_to_inbox_scoped(
    req: CaptureRequest, request: Request,
    context: ActiveContextSetV1 = Depends(require_capture_context),
) -> CaptureResponse | JSONResponse:
    return _capture_to_inbox(req, request, context)


@router.post(
    "/capture/compatibility",
    response_model=CaptureResponse,
    dependencies=[Depends(require_compatibility_mutation)],
)
def capture_to_inbox_compatibility(req: CaptureRequest, request: Request) -> CaptureResponse | JSONResponse:
    """Callable migrated route; activation in shipped HTML remains deferred."""

    return capture_to_inbox(req, request)


__all__ = ["router", "CaptureRequest", "CaptureResponse", "CAPTURE_APPENDED_EVENT"]
