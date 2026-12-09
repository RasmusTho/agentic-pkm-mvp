"""Companion UI workspace endpoints: read aggregate, vault browser, body update."""

from __future__ import annotations

import datetime
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
import errno
import functools
import inspect
import heapq
import json
import logging
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from app.meeting_context.note_review import NoteAcceptRequest, NoteProposalRequest
from app.meeting_context.capture_controller import MeetingCaptureStartRequest
from app.meeting_context.sidecar_cards import MeetingQuestionRequest

import app.api.routes.canvas as canvas_module
import app.panel.confirmation as confirm_module
from app.chat.reflection_conversation import (
    ReflectionConversationService,
    build_evening_reflection_offer,
    load_reflection_settings,
)
from app.agent_memory.candidate import (
    MemoryCandidate,
    MemoryType,
    validated_memory_scope_id,
)
from app.agent_memory.materialization import (
    MemoryMaterializationError,
    MemoryMaterializationResult,
    materialize_promoted_memory,
)
from app.agent_memory.promotion import (
    PromotedMemory,
    PromotionError,
    promote as promote_memory_candidate,
    reject as reject_memory_candidate,
    revise as revise_memory_candidate,
)
from app.agent_memory.review_decision_store import (
    ReviewDecisionRecord,
    ReviewDecisionStore,
    ReviewDecisionStoreError,
)
from app.agent_memory.review_queue import (
    MemoryCandidateReviewQueue,
    ReviewDecision,
    ReviewEntry,
    ReviewQueueError,
    ReviewStatus,
)
from app.agent_memory.posture_projection import (
    AgentMemoryPostureTarget,
    agent_memory_posture_for_artifacts,
)
from app.auth import api_key_header, require_loopback_or_api_key, resolve_auth_subject
from app.settings.models import SCREEN_CONTROL_KEYS
from app.text.helpers import (
    body_contains_frontmatter as _body_contains_frontmatter,
    content_hash as _content_hash,
    extract_title as _extract_title,
    split_frontmatter as _split_frontmatter,
)
from app.config.environment import active_environment
from app.config.activation_scope import runtime_activation_scope
from app.config.paths import (
    VaultRootMisconfiguredError,
    resolve_optional_vault_root,
)
from app.domain.commitments import (
    CommitmentRecord,
    query_next_and_waiting_commitments,
)
from app.calibration.scheduler import RevisitDue, due_revisits
from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
from app.receipts.outcome_receipt_log import (
    OUTCOME_RECEIPT_WRITE_ACTION,
    OutcomeValue,
    append_outcome_receipt,
    iter_outcome_receipts,
)
from app.receipts.revisit_dismissal_log import (
    REVISIT_DISMISSAL_WRITE_ACTION,
    append_revisit_dismissal,
    iter_revisit_dismissals,
)
from app.receipts.revisit_action_lock import revisit_action_lock
from app.api.routes.active_context_selection import get_selection_store
from app.api.routes.ingest_binding import ingest_binding_status
from app.api.request_active_context import (
    require_scoped_read_context,
    resolve_optional_scoped_read_context,
)
from app.instance.errors import RegistryError
from app.api.routes.vault_resolution import compatibility_selection_window
from app.api.compatibility_mutation import (
    HEADER_COMPATIBILITY_PRECONDITION,
    compatibility_selector_bridge,
    compatibility_write_target_window,
    make_vault_mutation_seal,
    reject_scoped_vault_mutation,
    require_compatibility_mutation,
    require_compatibility_write_root,
    require_compatibility_write_target,
    issue_compatibility_precondition,
)
from app.events.panel import (
    NoteRef,
    PanelActionMapping,
    PanelEventSource,
    PanelInfo,
    PanelIntentAction,
    PanelIntentEvent,
    PanelIntentPayload,
)
from app.health_contract import DEFAULT_CONTRACT
from app.knowledge.errors import KnowledgeWriteConflict
from app.knowledge.write_ops import read_note_text_with_version, write_note_from_absolute
from app.journaling.day_context import assemble_day_context
from app.observability.status_service import OrientationSignals, get_orientation_signals
from app.orientation.leave_point_cursor import latest_leave_point_projection
from app.orientation.runtime import build_orientation_frame
from app.panel.checkbox_projection import (
    PanelSelectableOption,
    extract_panel_selectable_options,
)
from app.panel.confirmation import StagedProposal
from app.receipts.artifact_receipts import ArtifactReceiptTarget, receipts_for_artifacts
from app.relevance import collect_now_moments
from app.resurfacing.runtime import evaluate_resurfacing_candidates
from app.services.artifact_identity import resolve_note_artifact_identity
from app.services.companion_note import is_companion_path
from app.services.commitment_persistence import load_commitments
from app.services.llm import LLMError
from app.tts.cache import TTSUnsafeCacheRootError, audio_path
from app.tts.config import load_tts_config
from app.tts.planning import TTSNormalizedTextEmptyError, build_tts_plan
from app.tts.service import synthesize_tts
from app.tts.status import tts_runtime_status
from app.vault.active_context import ActiveContextResolver
from app.vault.active_context_v1 import ActiveContextSetV1
from app.instance.context_bound_read import ContextBoundReadError, context_bound_read_window
from app.vault.layout import LAYOUT_NOTE_NAME
from app.vault.manager import (
    SETTINGS_DIR_NAME,
    MachineRole,
    VaultContext,
    VaultInitializationResult,
    VaultManager,
    VaultPermissions,
    existing_init_target_entries,
    get_vault_manager,
    is_vault_root,
    nearest_enclosing_vault_root,
    no_vault_context,
)
from app.instance.active_context_service import (
    ActiveContextSelectionService,
    ActiveContextServiceError,
    resolve_principal,
)
from app.instance.first_vault_bootstrap import (
    FirstVaultBootstrapError,
    FirstVaultPreconditionStore,
)
from app.instance.runtime import (
    InstanceRegistryRuntime,
    open_api_registry_runtime,
    open_local_operator_principal_store,
)
from app.instance.vault_registry import VaultRegistryStore
from app.instance.local_operator_principal import PrincipalPreflightError
from app.vault.paths import resolve_vault_system_dir_rel_or_default
from app.vault.settings_service import (
    SettingDefinition,
    SettingsService,
    SettingsValidationError,
    SettingsWriteError,
)
from app.write_guard import DEFAULT_WRITE_GUARD, WritesBlockedError
from app.config.database import runtime_database_is_named
from app.instance.compatibility_binding import compatibility_binding_for_root
from app.standing_questions.projection import rebuild_standing_questions_projection
from app.standing_questions.registration import register_question_explicitly

# MVR-05B3: every companion mutation carries the pre-05C seal (scoped carriers and
# misrouted migrated preconditions refused; a legacy write target proved to be
# the sole compatibility binding). The picker/initialize/reload/settings bridge
# moves that binding and is exempt from the write-target window only.
router = APIRouter(
    prefix="/companion",
    tags=["companion"],
    # The seal compares the durable compatibility binding with the selection
    # these routes actually resolve (the companion legacy adapter below).
    dependencies=[
        Depends(make_vault_mutation_seal(lambda: _legacy_companion_selected_root()))
    ],
)

logger = logging.getLogger(__name__)


def _reflection_now() -> datetime.datetime:
    """Local-time seam shared by offer evaluation and deterministic tests."""
    return datetime.datetime.now().astimezone()


class QuestionRegistrationRequest(BaseModel):
    """One explicit human request to register an open standing question."""

    text: str = Field(min_length=1)
    scope: str = Field(default="personal", min_length=1)


class QuestionRegistrationResponse(BaseModel):
    question_id: str
    status: Literal["open"]
    registered_via: Literal["explicit"]
    receipt_locator: str

_LAST_ACTIVE_LOAD_ATTEMPTED_ATTR = "_companion_last_active_load_attempted"


class ArtifactState(BaseModel):
    artifact_id: str | None
    artifact_kind: str = "human_note"
    note_path: str
    title: str
    body: str
    content_hash: str
    identity_source: str = "unknown"
    identity_state: str = "unknown"
    companion_of: str | None = None
    owns_identity: bool = True


class VaultIdentityState(BaseModel):
    vault_name: str
    channel: str
    provenance: str
    vault_id: str | None = None
    local_instance_id: str | None = None


class IngestBindingResponse(BaseModel):
    """Whether the watcher/worker are actually bound to the selected vault (#4969).

    The watcher is separately deployed, but its compatibility binding now
    follows the durable SETTINGS-05C prepare/commit/resume transaction. The
    rebind fields expose that protected phase and revision alongside the
    heartbeat comparison; display fields never choose a binding.
    """

    state: str
    bound: bool
    detail: str
    watcher_vault_path: str | None = None
    rebind_schema: str | None = None
    rebind_phase: str | None = None
    rebind_desired_revision: int | None = None
    rebind_applied_revision: int | None = None
    rebind_lifecycle_posture: str | None = None
    rebind_failure_posture: str | None = None


class CompanionTTSRequest(BaseModel):
    text: str = Field(..., min_length=1)
    language: str | None = None
    rate: float = Field(default=1.0, ge=0.5, le=2.0)


class CompanionTTSSegment(BaseModel):
    index: int
    text: str
    language: str
    provider: str | None = None
    voice_id: str | None = None


class CompanionTTSPlanResponse(BaseModel):
    enabled: bool
    local_only: bool
    allow_browser_fallback: bool
    allow_cloud_fallback: bool
    normalized_text: str
    language: str
    provider: str
    voice_id: str
    provider_available: bool
    provider_reason: str | None
    warnings: list[str] = Field(default_factory=list)
    cache_key: str
    cached: bool
    mixed_language: bool
    segments: list[CompanionTTSSegment]
    audio_url: str


class CompanionTTSSynthesizeResponse(BaseModel):
    ok: bool
    state: str
    cached: bool
    cache_key: str
    audio_url: str | None
    content_type: str
    provider: str
    language: str
    voice_id: str
    reason: str | None


class CompanionTTSStatusResponse(BaseModel):
    environment: dict[str, bool]
    config: dict[str, object]
    paths: dict[str, dict[str, object]]
    providers: dict[str, dict[str, object]]
    cache: dict[str, object]
    operator_receipt: dict[str, object]


class VaultContextResponse(BaseModel):
    status: str
    active_vault_id: str | None = None
    active_vault_name: str | None = None
    active_vault_path: str | None = None
    settings_path: str | None = None
    local_instance_id: str | None = None
    machine_role: str | None = None
    validation_error: str | None = None
    permissions: dict[str, bool] = Field(default_factory=dict)
    active_context: dict[str, Any] | None = None
    context_selection_id: str | None = None


class VaultSelectRequest(BaseModel):
    path: str = Field(..., min_length=1)
    remember: bool = True
    scoped_selection: bool = False


class VaultInitializeRequest(BaseModel):
    path: str = Field(..., min_length=1)
    vault_name: str | None = None
    machine_role: MachineRole = "primary"
    remember: bool = True
    # Explicit, understood confirmation that the human accepts writing the
    # settings scaffold into the chosen folder when that folder is already
    # populated (#2518). Default ``False`` so a non-empty target refuses with
    # 409 until the human confirms; an empty/new target ignores it.
    confirm: bool = False
    # Fresh no-vault initialization carries the authenticated single-use
    # precondition minted by ``/vault/initialize/bootstrap``.
    bootstrap_token: str | None = None
    scoped_selection: bool = False


class VaultInitializeResponse(BaseModel):
    context: VaultContextResponse
    created_files: list[str]
    skipped_existing_files: list[str]
    context_selection_id: str | None = None


class VaultInitializeBootstrapResponse(BaseModel):
    bootstrap_token: str
    expires_at: float
    target_fingerprint: str
    registry_revision: int
    compatibility_revision: int


class VaultSettingDefinitionResponse(BaseModel):
    key: str
    type: str
    description: str
    scope: str
    file: str | None = None
    editable_in_companion: bool
    editable: bool
    write_blocked_reason: str | None = None
    allowed_values: list[Any] = Field(default_factory=list)


class VaultSettingValueResponse(BaseModel):
    key: str
    value: Any
    scope: str
    source: str
    source_file: str | None = None


class VaultSettingsValidationErrorResponse(BaseModel):
    message: str
    source_file: str | None = None
    scope: str | None = None
    key: str | None = None


class KnownVaultResponse(BaseModel):
    ref: str
    path: str
    vault_id: str | None = None
    vault_name: str | None = None
    local_instance_id: str | None = None
    last_opened_at: str | None = None


class VaultSettingsResponse(BaseModel):
    context: VaultContextResponse
    settings_folder: str | None = None
    recent_vaults: list[KnownVaultResponse] = Field(default_factory=list)
    definitions: list[VaultSettingDefinitionResponse]
    settings: list[VaultSettingValueResponse]
    validation_errors: list[VaultSettingsValidationErrorResponse]


class VaultSelectionRequiredAction(BaseModel):
    kind: Literal["open_existing", "create_new", "open_recent"]
    label: str
    endpoint: str | None = None


class VaultSelectionRequiredResponse(BaseModel):
    state: Literal["vault_selection_required"] = "vault_selection_required"
    reason: Literal[
        "vault_root_misconfigured", "no_vault_bound", "uninitialized"
    ] = "vault_root_misconfigured"
    message: str
    configured_vault_root: str | None = None
    context: VaultContextResponse
    recent_vaults: list[KnownVaultResponse] = Field(default_factory=list)
    actions: list[VaultSelectionRequiredAction] = Field(default_factory=list)
    requested_note_path: str | None = None
    trace_id: str | None = None
    # Additive posture declaration consumed by the Companion picker.  It is
    # deliberately independent of picker ``reason``: a configured vault can
    # be temporarily unavailable without being uninitialized or misconfigured.
    runtime_reconnecting: bool = False


class VaultSettingUpdateRequest(BaseModel):
    key: str = Field(..., min_length=1)
    value: Any


class VaultSettingUpdateResponse(BaseModel):
    updated: VaultSettingValueResponse
    settings: VaultSettingsResponse


class VaultBrowseBreadcrumbSegment(BaseModel):
    """One clickable segment of the current browse path (#2565).

    ``name`` is the folder name for display; ``path`` is the absolute path of
    the directory at that point in the breadcrumb so a click navigates there. The
    breadcrumb is confined to the allowed base root: the first segment is the
    base itself, never an ancestor outside it.
    """

    name: str
    path: str


class VaultBrowseEntry(BaseModel):
    """An immediate subdirectory of the browsed folder (#2565).

    Only directories are listed (folder browser, not a file picker). ``is_vault``
    is the server-declared vault-detection verdict — the UI renders it, it does
    not classify locally. A vault folder offers "Open" (``vault.select``); a
    plain folder offers "Initialize a vault here" (``vault.initialize``).
    """

    name: str
    path: str
    is_vault: bool


class VaultBrowseResponse(BaseModel):
    """Read-only directory listing for the visual folder browser (#2565).

    The browser confines navigation to a configurable base root (``base``) and
    rejects any path that escapes it (see ``_resolve_browse_target``). Files are
    never listed; only immediate subdirectories. ``parent`` is the parent
    directory's absolute path when it is still within the base, else ``None``
    (the base is the floor — you cannot navigate above it). ``truncated`` is
    ``True`` when the directory held more than the configured cap.
    """

    path: str
    base: str
    is_vault: bool
    parent: str | None = None
    breadcrumb: list[VaultBrowseBreadcrumbSegment] = Field(default_factory=list)
    entries: list[VaultBrowseEntry] = Field(default_factory=list)
    truncated: bool = False


_BROWSE_EXCLUDE_DIR_PREFIXES = (".", "__")


def _vault_context_response(context: VaultContext) -> VaultContextResponse:
    permissions = _companion_vault_permissions(context)
    active_context = ActiveContextResolver().resolve(context)
    return VaultContextResponse(
        status=context.status,
        active_vault_id=context.active_vault_id,
        active_vault_name=context.active_vault_name,
        active_vault_path=context.active_vault_path,
        settings_path=context.settings_path,
        local_instance_id=context.local_instance_id,
        machine_role=context.machine_role,
        validation_error=context.validation_error,
        permissions={
            "enableVaultWatcher": permissions.enable_vault_watcher,
            "enableAutoIndexing": permissions.enable_auto_indexing,
            "allowWritesToVault": permissions.allow_writes_to_vault,
            "allowSharedSettingsEdits": permissions.allow_shared_settings_edits,
            "allowLocalSettingsEdits": permissions.allow_local_settings_edits,
        },
        active_context=asdict(active_context),
    )


# Authority-bearing vault-local keys: editing these grants or revokes
# project-write / settings-edit authority. A clone must NOT be able to grant
# itself authority it does not already hold via a plain local-settings edit, even
# with allowLocalSettingsEdits=true. Each key is gated by the *highest* class of
# authority it could grant, so no key can be used to escalate past its own ceiling:
#   - allowWritesToVault: grants vault-write authority -> require vault-write.
#   - allowSharedSettingsEdits: grants shared-settings authority -> require the
#     clone to already hold shared-settings authority (a satellite with writes
#     but allowSharedSettingsEdits=false must not flip it on itself and then edit
#     shared settings).
#   - machineRole: changing the role re-derives every permission default,
#     including shared-settings authority (e.g. satellite -> primary), so it is
#     the strongest escalation vector and requires shared-settings authority too.
_WRITE_AUTHORITY_LOCAL_KEYS = frozenset({"allowWritesToVault"})
_SHARED_EDIT_AUTHORITY_LOCAL_KEYS = frozenset({"machineRole", "allowSharedSettingsEdits"})


def _setting_blocked_reason(definition: SettingDefinition, context: VaultContext) -> str | None:
    if not definition.editable_in_companion:
        return "not editable in Companion UI"
    if definition.scope not in {"vault-shared", "vault-local"}:
        return "not a vault-scoped setting"
    if context.status != "selected":
        return f"requires selected vault; current status is {context.status}"
    permissions = _companion_vault_permissions(context)
    if definition.scope == "vault-shared":
        if not permissions.allow_writes_to_vault:
            return "writes disabled by machine role or local permission"
        if not permissions.allow_shared_settings_edits:
            return "shared settings edits disabled for this local role"
    if definition.scope == "vault-local":
        if not permissions.allow_local_settings_edits:
            return "local settings edits disabled for this local role"
        # Read-only ceiling / no self-escalation, gated by authority class.
        if (
            definition.key in _WRITE_AUTHORITY_LOCAL_KEYS
            and not permissions.allow_writes_to_vault
        ):
            return "authority-bearing local setting cannot be changed without vault-write authority"
        if definition.key in _SHARED_EDIT_AUTHORITY_LOCAL_KEYS and (
            not permissions.allow_writes_to_vault
            or not permissions.allow_shared_settings_edits
        ):
            return "authority-bearing local setting cannot be changed without shared-settings-edit authority"
    return None


def _setting_definition_response(
    definition: SettingDefinition,
    context: VaultContext,
) -> VaultSettingDefinitionResponse:
    blocked_reason = _setting_blocked_reason(definition, context)
    return VaultSettingDefinitionResponse(
        key=definition.key,
        type=definition.type,
        description=definition.description,
        scope=definition.scope,
        file=definition.file,
        editable_in_companion=definition.editable_in_companion,
        editable=blocked_reason is None,
        write_blocked_reason=blocked_reason,
        allowed_values=list(definition.allowed_values),
    )


def _setting_value_response(setting: Any) -> VaultSettingValueResponse:
    return VaultSettingValueResponse(
        key=setting.key,
        value=setting.value,
        scope=setting.scope,
        source=setting.source,
        source_file=setting.source_file,
    )


def _settings_error_response(error: SettingsValidationError) -> VaultSettingsValidationErrorResponse:
    return VaultSettingsValidationErrorResponse(
        message=error.message,
        source_file=error.source_file,
        scope=error.scope,
        key=error.key,
    )


def _recent_vaults_response() -> list[KnownVaultResponse]:
    if _SCOPED_COMPANION_READ.get() is not None:
        # The process-wide picker recents belong to the legacy single-binding
        # selector, not to the request's bound vault; never publish them on a
        # scoped read.
        return []
    manager = _legacy_companion_vault_manager()
    try:
        settings = manager.app_local_store.load()
    except Exception:
        return []
    items = sorted(
        settings.known_vaults.values(),
        key=lambda item: item.last_opened_at or "",
        reverse=True,
    )
    return [
        KnownVaultResponse(
            ref=item.ref,
            path=item.path,
            vault_id=item.vault_id,
            vault_name=item.vault_name,
            local_instance_id=item.local_instance_id,
            last_opened_at=item.last_opened_at,
        )
        for item in items
    ]


def _vault_selection_required_context(
    exc: VaultRootMisconfiguredError,
) -> VaultContext:
    return VaultContext(
        status="missing",
        active_vault_path=str(exc.configured_path),
        validation_error=str(exc),
    )


def _vault_selection_required_response(
    exc: VaultRootMisconfiguredError,
    *,
    requested_note_path: str | None = None,
    trace_id: str | None = None,
) -> VaultSelectionRequiredResponse:
    return VaultSelectionRequiredResponse(
        message=(
            "The configured vault path is missing. Open an existing vault or "
            "choose a recent vault to continue."
        ),
        configured_vault_root=str(exc.configured_path),
        context=_vault_context_response(_vault_selection_required_context(exc)),
        recent_vaults=_recent_vaults_response(),
        actions=[
            VaultSelectionRequiredAction(
                kind="open_existing",
                label="Open existing vault",
                endpoint="/api/companion/vault/select",
            ),
            VaultSelectionRequiredAction(
                kind="create_new",
                label="Create new vault",
                endpoint="/api/companion/vault/initialize",
            ),
            VaultSelectionRequiredAction(
                kind="open_recent",
                label="Open recent vault",
                endpoint="/api/companion/vault/select",
            ),
        ],
        requested_note_path=requested_note_path,
        trace_id=trace_id,
    )


def _runtime_reconnecting_for_configured_vault(
    configured_vault_root: Path | None,
) -> bool:
    """Return the declared transient-runtime posture for a configured vault.

    The picker must never infer reachability from an exception message or from
    its own ``reason``.  ``unhealthy`` is the health contract's explicit
    runtime-unavailable state (and is the state that makes ``/readyz`` return
    503); all other contract states leave the additive field false.
    """
    if configured_vault_root is None:
        return False
    try:
        health = DEFAULT_CONTRACT.evaluate()
    except Exception:
        # A failed read cannot honestly declare the reconnecting posture.
        return False
    return health.get("state") == "unhealthy"


def _no_vault_selection_required_response(
    *,
    requested_note_path: str | None = None,
    trace_id: str | None = None,
    configured_vault_root: Path | None = None,
) -> VaultSelectionRequiredResponse:
    return VaultSelectionRequiredResponse(
        reason="no_vault_bound",
        message=(
            "No vault is selected. Open the configured vault, choose a recent "
            "vault, or create a new vault to continue."
            if configured_vault_root is not None
            else "No vault is bound. Open an existing vault, choose a recent "
            "vault, or create a new vault to continue."
        ),
        configured_vault_root=str(configured_vault_root)
        if configured_vault_root is not None
        else None,
        context=_vault_context_response(VaultContext(status="none")),
        recent_vaults=_recent_vaults_response(),
        actions=[
            VaultSelectionRequiredAction(
                kind="open_existing",
                label="Open existing vault",
                endpoint="/api/companion/vault/select",
            ),
            VaultSelectionRequiredAction(
                kind="create_new",
                label="Create new vault",
                endpoint="/api/companion/vault/initialize",
            ),
            VaultSelectionRequiredAction(
                kind="open_recent",
                label="Open recent vault",
                endpoint="/api/companion/vault/select",
            ),
        ],
        requested_note_path=requested_note_path,
        trace_id=trace_id,
        runtime_reconnecting=_runtime_reconnecting_for_configured_vault(
            configured_vault_root
        ),
    )


def _uninitialized_selection_required_response(
    *,
    selected_vault_path: Path | None = None,
    requested_note_path: str | None = None,
    trace_id: str | None = None,
) -> VaultSelectionRequiredResponse:
    """Picker/init response for a selected-but-uninitialized vault write.

    Mirrors :func:`_no_vault_selection_required_response` but names the residual
    state ``uninitialized`` so the picker/init path can distinguish a vault that
    is selected and readable but not yet initialized (#2336) from a genuinely
    unselected (``no_vault_bound``) context. The selected directory is surfaced
    on ``configured_vault_root`` so the caller can offer initialization.
    """
    return VaultSelectionRequiredResponse(
        reason="uninitialized",
        message=(
            "The selected vault is not initialized yet. Initialize it to enable "
            "writes, or open a different vault to continue."
        ),
        configured_vault_root=str(selected_vault_path)
        if selected_vault_path is not None
        else None,
        context=_vault_context_response(
            VaultContext(
                status="uninitialized",
                active_vault_path=str(selected_vault_path)
                if selected_vault_path is not None
                else None,
            )
        ),
        recent_vaults=_recent_vaults_response(),
        actions=[
            VaultSelectionRequiredAction(
                kind="open_existing",
                label="Open existing vault",
                endpoint="/api/companion/vault/select",
            ),
            VaultSelectionRequiredAction(
                kind="create_new",
                label="Create new vault",
                endpoint="/api/companion/vault/initialize",
            ),
            VaultSelectionRequiredAction(
                kind="open_recent",
                label="Open recent vault",
                endpoint="/api/companion/vault/select",
            ),
        ],
        requested_note_path=requested_note_path,
        trace_id=trace_id,
    )


def _vault_settings_response(context: VaultContext) -> VaultSettingsResponse:
    service = SettingsService()
    resolution = service.resolve(context)
    editable_definitions = [
        definition
        for definition in service.registry.definitions
        if definition.requires_vault or definition.scope in {"vault-shared", "vault-local"}
    ]
    return VaultSettingsResponse(
        context=_vault_context_response(context),
        settings_folder=context.settings_path,
        recent_vaults=_recent_vaults_response(),
        definitions=[
            _setting_definition_response(definition, context)
            for definition in editable_definitions
        ],
        settings=[
            _setting_value_response(resolution.settings[definition.key])
            for definition in editable_definitions
            if definition.key in resolution.settings
        ],
        validation_errors=[
            _settings_error_response(error)
            for error in resolution.validation_errors
        ],
    )


class NoVaultBoundError(RuntimeError):
    """Raised when no vault is selected.

    Distinct from :class:`VaultRootMisconfiguredError` (a *set-but-missing*
    vault root, #1757). Per the Option-2 decision (2026-06-20, #2309) a
    configured ``VAULT_ROOT`` is no longer silently adopted as the active
    vault: when nothing is selected the companion boundary routes to the
    no-vault picker instead of reading the configured root or defaulting to
    ``./vault`` (#2006 / no-vault idle-boot invariant). The configured-but-
    unselected root (if any) is carried on ``configured_path`` so the picker
    can offer it as a one-click open rather than reading it.
    """

    def __init__(self, message: str, *, configured_path: Path | None = None) -> None:
        super().__init__(message)
        self.configured_path = configured_path


class VaultUninitializedError(RuntimeError):
    """Raised when a write boundary resolves a selected-but-uninitialized vault.

    Distinct from :class:`NoVaultBoundError` (genuinely unselected — ``none`` /
    ``missing`` / ``invalid``). A selected vault that is readable but not yet
    initialized (#2309) must not be written to (Codex #2325 P1), and the picker/
    init path needs to name that residual state ``uninitialized`` rather than
    collapsing it into ``no_vault_bound`` (#2336). The selected directory is
    carried on ``selected_path`` so the response can offer initialization.
    """

    def __init__(self, message: str, *, selected_path: Path | None = None) -> None:
        super().__init__(message)
        self.selected_path = selected_path


# Vault statuses whose selected directory is an existing, readable vault root.
# Reads work for a *selected* vault even before it is fully initialized
# (Design-Handoff settings present); writes/permissions still require the
# ``selected`` status via :meth:`VaultManager.permissions_for_context`. A
# ``none`` / ``missing`` / ``invalid`` context has no readable selected
# directory and routes to the picker.
_READABLE_SELECTED_STATUSES: frozenset[str] = frozenset({"selected", "uninitialized"})


# --- MVR-05B2: companion reads on the per-request ActiveContextSet ------------
#
# Companion read routes are migrated in place, so one URL serves two separately
# identified journeys:
#
# * A request that presents a selection carrier resolves its own immutable
#   ActiveContextSet (``resolve_optional_scoped_read_context``) and the whole
#   route runs inside ``context_bound_read_window``: the shared binding lease is
#   held from final registry/principal/ownership revalidation through
#   filesystem, retrieval and cache I/O *and* response serialization. Every
#   helper below reads the bound root from ``_SCOPED_COMPANION_READ`` and never
#   consults the process-wide selector for such a request.
# * A carrier-free request keeps the legacy single-binding journey. Its only
#   global vault lookups are the three ``_legacy_*`` compatibility adapters,
#   which tests/architecture/context_boundary_inventory.py lists as retained
#   until the single-binding compatibility selector retires (MVR-06).


@dataclass(frozen=True)
class _ScopedCompanionRead:
    """The one binding a scoped companion read is bound to, under its lease."""

    # ``None`` for a healthy explicit zero-binding selection (the scoped no-vault
    # journey): routes render their no-vault picker state for it.
    vault_binding_id: str | None
    root: Path | None
    context_generation: int
    vault_context: VaultContext
    # Stateless classifier for this root; never the process-wide selector.
    validator: VaultManager


_SCOPED_COMPANION_READ: ContextVar[_ScopedCompanionRead | None] = ContextVar(
    "companion_scoped_read", default=None
)
_SCOPED_READ_ROUTE_PARAMETER = "mvr05b2_active_context"


def _legacy_companion_vault_manager() -> VaultManager:
    """Carrier-free compatibility adapter: the process-wide single-binding selector."""

    return get_vault_manager()


def _legacy_configured_vault_root(
    *, environment: Literal["dev", "prod", "test"] | None = None
) -> Path | None:
    """Carrier-free compatibility adapter: the configured, unselected vault root."""

    if environment is None:
        return resolve_optional_vault_root()
    return resolve_optional_vault_root(environment=environment)


def _legacy_vault_root_env_value() -> str:
    """Carrier-free compatibility adapter: raw ``VAULT_ROOT`` for identity provenance."""

    return os.getenv("VAULT_ROOT", "").strip()


def _companion_vault_permissions(context: VaultContext) -> VaultPermissions:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return scoped.validator.permissions_for_context(context)
    return _legacy_companion_vault_manager().permissions_for_context(context)


def _companion_read_vault_context() -> VaultContext:
    """The vault context a companion read renders: bound binding, else legacy."""

    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return scoped.vault_context
    return _companion_vault_context_with_lazy_last_active(_legacy_companion_vault_manager())


def _scoped_vault_context(
    validator: VaultManager, root: Path, context: ActiveContextSetV1
) -> VaultContext:
    """Write-free classification carrying the binding's stable identity.

    A scoped read never heals identity, so a vault whose settings omit an id would
    otherwise get a fresh request-local UUID on every read. The selection's binding
    snapshot already names the stable identity; prefer it.
    """

    classified = validator.validate_vault(root, heal_identity=False)
    binding = context.source_bindings[0]
    return replace(
        classified,
        active_vault_id=binding.vault_id or classified.active_vault_id,
        local_instance_id=binding.local_instance_id or classified.local_instance_id,
    )


@contextmanager
def _companion_scoped_read_window(context: ActiveContextSetV1) -> Iterator[_ScopedCompanionRead]:
    """Bind one companion read to ``context`` under its shared binding lease."""

    if len(context.source_bindings) > 1:
        # Companion read surfaces render exactly one vault. A many-binding
        # selection is refused rather than silently narrowed to one of them.
        raise HTTPException(status_code=409, detail="active_context_single_binding_required")
    registry_path = (os.getenv("INSTANCE_VAULT_REGISTRY_PATH") or "").strip()
    if not registry_path:
        raise HTTPException(status_code=503, detail="instance registry is not bound on this process")
    registry = VaultRegistryStore(Path(registry_path).expanduser().resolve(strict=False))
    try:
        # A valid explicit empty selection is the healthy scoped no-vault journey.
        # It still runs inside the read window, so the principal read-effect fence
        # holds through response publication exactly as for a bound read.
        with context_bound_read_window(context, registry_store=registry) as roots:
            validator = VaultManager()
            if roots:
                source = roots[0]
                scoped = _ScopedCompanionRead(
                    vault_binding_id=source.vault_binding_id,
                    root=source.root,
                    context_generation=source.context_generation,
                    vault_context=_scoped_vault_context(validator, source.root, context),
                    validator=validator,
                )
            else:
                scoped = _ScopedCompanionRead(
                    vault_binding_id=None,
                    root=None,
                    context_generation=context.generation,
                    vault_context=no_vault_context(),
                    validator=validator,
                )
            token = _SCOPED_COMPANION_READ.set(scoped)
            try:
                yield scoped
            finally:
                _SCOPED_COMPANION_READ.reset(token)
    except ContextBoundReadError as exc:
        raise HTTPException(status_code=409, detail="active_context_read_unavailable") from exc


def _document_read_principal(
    request: Request, api_key: str | None = Depends(api_key_header),
) -> str | None:
    if any(name in request.headers for name in ("X-Active-Context-Session", "X-Active-Context-Override")):
        return None
    registry_path = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
    if not registry_path:
        return None
    try:
        principal = _authenticated_principal_id(request, api_key, Path(registry_path))
        snapshot = VaultRegistryStore(Path(registry_path)).read_existing()
    except (HTTPException, RegistryError, OSError):
        # Preserve the legacy read projection, but never grant a write proof to
        # an unauthenticated caller or initialize/repair unqualified state.
        return None
    return principal if (
        snapshot.settings_rebind is not None
        and snapshot.settings_rebind.get("candidateBindingId") is not None
    ) else None


def _scoped_companion_document_read(endpoint: Callable[..., Any]) -> Callable[..., Any]:
    return _scoped_companion_read(endpoint, document_write_proof=True)


def _scoped_companion_read(
    endpoint: Callable[..., Any], *, document_write_proof: bool = False,
) -> Callable[..., Any]:
    """Migrate one companion read route onto the per-request ActiveContextSet.

    Adds the carrier dependency to the route. A carrier-bearing request runs the
    route inside :func:`_companion_scoped_read_window` and serializes the
    response before the lease is released, so a revocation cannot complete
    between the read and its publication. A carrier-free request (or a direct
    in-process call) runs the unchanged legacy body.
    """

    signature = inspect.signature(endpoint)
    carrier = inspect.Parameter(
        _SCOPED_READ_ROUTE_PARAMETER,
        inspect.Parameter.KEYWORD_ONLY,
        default=Depends(resolve_optional_scoped_read_context),
        annotation=ActiveContextSetV1 | None,
    )

    @functools.wraps(endpoint)
    def route(*args: Any, **kwargs: Any) -> Any:
        context = kwargs.pop(_SCOPED_READ_ROUTE_PARAMETER, None)
        principal = kwargs.pop("mvr05b5_document_principal", None)
        if context is None and principal is not None:
            from app.instance.settings_rebind import SettingsRebindStore

            registry = VaultRegistryStore(Path(os.environ["INSTANCE_VAULT_REGISTRY_PATH"]))
            # One sync worker owns this lock through content and serialization;
            # no thread-owned lock spans a FastAPI dependency yield.
            with _legacy_companion_vault_manager().selection_window():
                with compatibility_write_target_window(selected_root=_legacy_companion_selected_root) as root:
                    result = endpoint(*args, **kwargs)
                    response = JSONResponse(content=jsonable_encoder(result))
                    if root is not None and not isinstance(result, VaultSelectionRequiredResponse):
                        binding_id = SettingsRebindStore(registry).compatibility_binding_id()
                        response.headers[HEADER_COMPATIBILITY_PRECONDITION] = issue_compatibility_precondition(
                            binding_id=binding_id, principal_id=principal, registry=registry,
                        )
                    return response
        if context is None:
            return endpoint(*args, **kwargs)
        with _companion_scoped_read_window(context):
            result = endpoint(*args, **kwargs)
            if isinstance(result, Response):
                return result
            return JSONResponse(content=jsonable_encoder(result))

    extra_parameters = [carrier]
    if document_write_proof:
        extra_parameters.append(inspect.Parameter(
            "mvr05b5_document_principal", inspect.Parameter.KEYWORD_ONLY,
            default=Depends(_document_read_principal), annotation=str | None,
        ))
    setattr(
        route,
        "__signature__",
        signature.replace(parameters=[*signature.parameters.values(), *extra_parameters]),
    )
    return route


def _scoped_companion_vault_root(
    scoped: _ScopedCompanionRead,
    *,
    require_initialized: bool,
    context_snapshot_out: dict[str, VaultContext] | None,
) -> Path:
    context = scoped.vault_context
    if scoped.root is None:
        # Scoped zero-binding selection: the same no-vault picker state as a
        # carrier-free request with nothing selected, without consulting it.
        raise NoVaultBoundError("no vault is selected", configured_path=None)
    if require_initialized and context.status == "uninitialized":
        # Read-before-initialize: a provisional binding is readable but the
        # entry/write gates still name the residual ``uninitialized`` state.
        raise VaultUninitializedError(
            "the selected vault is not initialized",
            selected_path=scoped.root,
        )
    allowed = frozenset({"selected"}) if require_initialized else _READABLE_SELECTED_STATUSES
    if context.status not in allowed:
        # The bound binding is not a readable vault. Refuse; never fall back to
        # another selection or to the picker of the legacy selector.
        raise HTTPException(status_code=409, detail="active_context_vault_unreadable")
    if context_snapshot_out is not None:
        context_snapshot_out["context"] = context
    return scoped.root


def _legacy_companion_selected_root() -> Path | None:
    """The legacy selection a companion mutation resolves, or ``None`` without one.

    The pre-05C write seal compares it with the durable compatibility binding.
    Mutations never run inside a scoped read, so this is always the carrier-free
    compatibility journey.
    """

    try:
        return _active_companion_vault_root()
    except (VaultRootMisconfiguredError, VaultUninitializedError, NoVaultBoundError):
        return None


def _active_companion_vault_root(
    *,
    require_initialized: bool = False,
    context_snapshot_out: dict[str, VaultContext] | None = None,
) -> Path:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return _scoped_companion_vault_root(
            scoped,
            require_initialized=require_initialized,
            context_snapshot_out=context_snapshot_out,
        )
    manager = _legacy_companion_vault_manager()
    context = _companion_vault_context_with_lazy_last_active(manager)
    # Writes require a fully-initialized vault (status ``selected``); reads also
    # accept a selected-but-``uninitialized`` directory (#2309). An uninitialized
    # vault is readable but never writable (Codex #2325 P1): the human must
    # initialize it before a write boundary will resolve its root.
    allowed = frozenset({"selected"}) if require_initialized else _READABLE_SELECTED_STATUSES
    if context.status in allowed and context.active_vault_path:
        if context_snapshot_out is not None:
            context_snapshot_out["context"] = context
        return Path(context.active_vault_path).expanduser()
    # A write boundary on a selected-but-``uninitialized`` vault is blocked, but
    # the residual state is distinct from a genuinely unselected context: name it
    # ``uninitialized`` so the picker/init path can offer initialization rather
    # than collapsing it into ``no_vault_bound`` (#2336). The selected directory
    # is carried so the response can surface it.
    if (
        require_initialized
        and context.status == "uninitialized"
        and context.active_vault_path
    ):
        raise VaultUninitializedError(
            "the selected vault is not initialized",
            selected_path=Path(context.active_vault_path).expanduser(),
        )
    # No vault is selected. Per the no-vault idle-boot invariant (#2005/#2006)
    # and the Option-2 decision (2026-06-20, #2309), the configured VAULT_ROOT
    # is NOT silently read as the active vault — selection is the only source
    # of truth. A set-but-missing VAULT_ROOT still surfaces as
    # VaultRootMisconfiguredError; a set-and-present root is offered to the
    # picker as a one-click open (``configured_path``) but never read until the
    # human selects it.
    configured = _legacy_configured_vault_root()  # raises on set-but-missing
    raise NoVaultBoundError("no vault is selected", configured_path=configured)


def _active_companion_vault_root_or_picker(
    *,
    requested_note_path: str | None = None,
    trace_id: str | None = None,
    require_initialized: bool = False,
    context_snapshot_out: dict[str, VaultContext] | None = None,
) -> Path | VaultSelectionRequiredResponse:
    """Resolve the active vault root, or the picker state when none is bound.

    Shared no-vault routing for the companion boundaries: a set-but-missing
    ``VAULT_ROOT`` yields the ``vault_root_misconfigured`` picker state and an
    unset / no-vault selection yields the ``no_vault_bound`` picker state. Both
    return 200, never a 500 and never a silent ``./vault`` default.

    ``require_initialized=True`` (write boundaries) additionally routes a
    selected-but-``uninitialized`` vault to the picker, so a write never lands
    on a vault that has not been initialized (Codex #2325 P1). That blocked write
    yields the ``uninitialized`` picker state, distinct from ``no_vault_bound``,
    so the picker/init path can offer initialization (#2336).
    """
    try:
        if context_snapshot_out is not None:
            return _active_companion_vault_root(
                require_initialized=require_initialized,
                context_snapshot_out=context_snapshot_out,
            )
        return _active_companion_vault_root(require_initialized=require_initialized)
    except VaultRootMisconfiguredError as exc:
        return _vault_selection_required_response(
            exc,
            requested_note_path=requested_note_path,
            trace_id=trace_id,
        )
    except VaultUninitializedError as exc:
        return _uninitialized_selection_required_response(
            selected_vault_path=exc.selected_path,
            requested_note_path=requested_note_path,
            trace_id=trace_id,
        )
    except NoVaultBoundError as exc:
        return _no_vault_selection_required_response(
            requested_note_path=requested_note_path,
            trace_id=trace_id,
            configured_vault_root=exc.configured_path,
        )


@router.post(
    "/questions/register",
    response_model=QuestionRegistrationResponse | VaultSelectionRequiredResponse,
    dependencies=[Depends(require_loopback_or_api_key)],
)
def register_companion_question(
    req: QuestionRegistrationRequest,
) -> QuestionRegistrationResponse | VaultSelectionRequiredResponse:
    """Register text the owner explicitly supplied; no proposal parse is involved."""
    vault_root = _active_companion_vault_root_or_picker(require_initialized=True)
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    try:
        note, receipt = register_question_explicitly(
            text=req.text, scope=req.scope, vault_root=vault_root
        )
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "writeguard_blocked", "state": "blocked", "message": str(exc)},
        ) from exc
    if runtime_database_is_named(os.environ):
        try:
            binding_id = compatibility_binding_for_root(vault_root)
            rebuild_standing_questions_projection(vault_root, vault_binding_id=binding_id)
        except Exception:
            # Registration is already durable in the vault; a later watcher
            # pass repairs the query projection, and the read route fails closed
            # while it remains stale.
            logger.exception("standing-question projection refresh failed after registration")
    return QuestionRegistrationResponse(
        question_id=note["question_id"],
        status="open",
        registered_via="explicit",
        receipt_locator=str(receipt.locator),
    )


def _companion_vault_context_with_lazy_last_active(manager: Any) -> VaultContext:
    context = manager.context
    if context.status == "none" and not getattr(manager, _LAST_ACTIVE_LOAD_ATTEMPTED_ATTR, False):
        setattr(manager, _LAST_ACTIVE_LOAD_ATTEMPTED_ATTR, True)
        context = manager.load_last_active()
    return context


@router.get(
    "/vault/context",
    response_model=VaultContextResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def read_companion_vault_context() -> VaultContextResponse | VaultSelectionRequiredResponse:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return _vault_context_response(scoped.vault_context)
    manager = _legacy_companion_vault_manager()
    context = manager.context
    if context.status == "none":
        context = manager.load_last_active()
    if context.status == "none":
        # No selected vault and none restored from last-active. Distinguish a
        # set-but-missing VAULT_ROOT (#1757) from the unset / no-vault case
        # (#2006): both return the vault_selection_required picker state (200,
        # never a 500 or a silent ./vault default), with known_vaults surfaced.
        try:
            root = _legacy_configured_vault_root()
        except VaultRootMisconfiguredError as exc:
            return _vault_selection_required_response(exc)
        if root is None:
            return _no_vault_selection_required_response()
    return _vault_context_response(context)


@router.post(
    "/vault/select",
    response_model=VaultContextResponse,
    dependencies=[Depends(require_loopback_or_api_key)],
)
@compatibility_selector_bridge
def select_companion_vault(
    req: VaultSelectRequest,
    request: Request,
    api_key: str | None = Depends(api_key_header),
) -> VaultContextResponse:
    # Only the explicit picker command may create a new scoped handoff. A read
    # (including a stale session) never reaches this branch or remints intent.
    registry_path = None
    if req.scoped_selection:
        _runtime, registry_path = _first_vault_runtime()
        _authenticated_principal_id(request, api_key, registry_path)
    from app.instance.filesystem_identity import resolve_filesystem_root_identity, same_filesystem_root

    # Freeze the physical target before entering the rebind, which can wait on
    # the watcher. Re-resolving a user alias after that wait could select A but
    # mint a bearer for a newly retargeted B.
    selected_identity = resolve_filesystem_root_identity(Path(req.path)) if req.scoped_selection else None
    selected_path = Path(selected_identity.canonical_path) if selected_identity is not None else Path(req.path)
    manager = get_vault_manager()
    if not req.scoped_selection:
        # Keep the legacy call entry and its existing lock admission unchanged.
        return _vault_context_response(manager.select_vault(selected_path, remember=req.remember))
    with manager.selection_window():
        context = manager.select_vault(selected_path, remember=req.remember)
        response = _vault_context_response(context)
        if registry_path is not None:
            target = resolve_filesystem_root_identity(selected_path)
            if target != selected_identity:
                raise HTTPException(status_code=409, detail="reselection_required: selected root identity changed")
            matches = [
                item.vault_binding_id
                for item in VaultRegistryStore(registry_path).load().registrations.values()
                if same_filesystem_root(resolve_filesystem_root_identity(item.path), target)
            ]
            if context.status != "selected" or len(matches) != 1:
                raise HTTPException(status_code=409, detail="reselection_required: selected binding is not resolvable")
            response.context_selection_id = _create_initialized_scoped_selection(
                request=request, api_key=api_key, registry_path=registry_path, binding_id=matches[0]
            )
        return response


# --- Visual folder browser (#2565) ------------------------------------------
#
# Path-safety model (single-actor / trusted-LAN per project posture, but the
# endpoint must still be containment-safe, not an arbitrary-filesystem read):
#
#   1. Browsing is confined to a single configurable BASE ROOT
#      (``VAULT_BROWSE_ROOT``, else the configured vault's PARENT, else the
#      runtime vault-mount base, else the process home — see
#      ``_resolve_browse_base``). The base is resolved to its realpath once.
#   2. EVERY requested path is resolved to its realpath (``Path.resolve``, which
#      collapses ``..`` and follows symlinks) and must be the base or a
#      descendant of it. Anything else — ``..`` traversal, an absolute path
#      outside the base, or a symlink whose target escapes the base — is
#      rejected with 400, because the realpath comparison is done AFTER symlink
#      resolution, so a symlink pointing outside the base fails containment.
#   3. Only directories are ever listed, and only the IMMEDIATE children
#      (folders only — never files). The number of entries is capped
#      (``VAULT_BROWSE_MAX_ENTRIES``) so a huge directory cannot exhaust memory.
#   4. The base itself is the floor: ``parent`` is ``None`` at the base, so the
#      browser can never walk above the base.
#
# This is intentionally a read-only listing surface. It does not select,
# initialize, or otherwise mutate anything — selection/initialization stay on
# the existing ``vault.select`` / ``vault.initialize`` authority.


def _parse_browse_max_entries() -> int:
    raw = (os.getenv("VAULT_BROWSE_MAX_ENTRIES") or "").strip()
    try:
        value = int(raw) if raw else 1000
    except ValueError:
        return 1000
    return value if value > 0 else 1000


_BROWSE_MAX_ENTRIES = _parse_browse_max_entries()


def _resolve_browse_base() -> Path:
    """Resolve the base root the folder browser is confined to (#2565).

    Resolution order, first that yields a usable directory:

    1. ``VAULT_BROWSE_ROOT`` env override (explicit operator choice);
    2. the configured vault's PARENT directory (so the human browses the folder
       that holds their vault — e.g. the iCloud Obsidian container), resolved via
       the optional resolver so a missing/unset root degrades rather than raises;
    3. the filesystem root (``/``) as the default base, so a fresh install can
       navigate to wherever the host vaults are mounted without the operator
       preconfiguring a base (the base floor would otherwise dead-end first run).

    Always returned as a realpath so the containment check compares like with
    like. Never raises: a misconfigured/unset vault root falls through to ``/``.
    """
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None and scoped.root is not None:
        # A scoped browse is confined to its own bound root -- before the global
        # VAULT_BROWSE_ROOT override and never its parent, either of which may
        # hold another registered vault.
        return scoped.root.expanduser().resolve()
    override = (os.getenv("VAULT_BROWSE_ROOT") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        try:
            return candidate.resolve()
        except (OSError, RuntimeError):
            # RuntimeError: a symlink loop in VAULT_BROWSE_ROOT itself; degrade
            # to the unresolved path rather than 500 every browse request (this
            # helper runs before the request-path guards and promises not to raise).
            return candidate

    try:
        # Channel-aware (pass the active environment, like the other companion
        # helpers): a channel-specific binding such as PKM_ENVIRONMENT=test +
        # VAULT_ROOT_TEST must resolve the configured vault's parent as the base —
        # otherwise it is ignored and the base falls through to '/', broadening
        # the first picker screen to the whole tree (#2565 Codex P2).
        # A scoped request browses beside its own bound root instead.
        configured = (
            None
            if scoped is not None
            else _legacy_configured_vault_root(environment=active_environment())
        )
    except VaultRootMisconfiguredError:
        configured = None
    if configured is not None:
        try:
            parent = configured.expanduser().resolve().parent
        except (OSError, RuntimeError):
            parent = configured.expanduser().parent
        if parent.is_dir():
            return parent

    # Fresh install / standard Compose posture (no VAULT_BROWSE_ROOT, no
    # configured VAULT_ROOT): default to the filesystem root so the visual picker
    # can navigate to wherever the host vaults are mounted (e.g. /Users,
    # /Volumes, or a bind-mount path) WITHOUT the operator preconfiguring a base
    # — otherwise the base floor (parent=None) dead-ends fresh installs. Safe
    # here: the endpoint lists folder names only (never file content), is
    # require_loopback_or_api_key-gated with the real client auth forwarded by
    # the page-server proxy, and is single-user/trusted-LAN. Operators can still
    # narrow the surface by setting VAULT_BROWSE_ROOT.
    return Path("/").resolve()


def _is_within_base(candidate: Path, base: Path) -> bool:
    """True iff ``candidate`` is ``base`` or a descendant of it (realpaths)."""
    if candidate == base:
        return True
    try:
        candidate.relative_to(base)
        return True
    except ValueError:
        return False


def _resolve_browse_target(requested: str, base: Path) -> Path:
    """Resolve a requested browse path to a contained realpath, or reject.

    The requested path may be absolute or relative. It is resolved to its
    realpath (collapsing ``..`` and following symlinks) and must be the base or a
    descendant — otherwise a 400 is raised (containment failure). An empty
    request resolves to the base itself.
    """
    text = (requested or "").strip()
    if not text:
        return base
    # SECURITY (CodeQL py/path-injection — contained, by design): `text` is a
    # user-supplied directory path, but it is used ONLY to list folder names
    # (never to read file content), and it is hard-contained to `base`: it is
    # realpath-resolved below (collapsing `..`, following symlinks) and then
    # `_is_within_base` rejects anything that is not the base or a descendant —
    # so `..` traversal, absolute-outside paths, and symlink escapes all raise
    # 400. The endpoint is loopback/API-key gated, single-user/trusted-LAN.
    # CodeQL does not recognise the `relative_to` containment as a sanitizer, so
    # its alert on this line is a false positive (dismissed; see PR #2572).
    raw = Path(text).expanduser()
    if not raw.is_absolute():
        raw = base / raw
    try:
        # Python 3.14's non-strict Path.resolve() no longer raises for a
        # self-referential symlink. stat() still follows the link and reports
        # ELOOP, giving this endpoint one version-independent loop signal
        # before resolve() and the directory check could turn it into a 404.
        raw.stat()
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise HTTPException(status_code=400, detail="invalid browse path") from exc
    try:
        resolved = raw.resolve()
    except (OSError, RuntimeError) as exc:
        # RuntimeError: Path.resolve() raises it (not OSError) on a symlink loop;
        # a bad symlink in the requested path must be a 400, never a 500.
        raise HTTPException(status_code=400, detail="invalid browse path") from exc
    if not _is_within_base(resolved, base):
        # Containment failure: ``..`` traversal, an absolute path outside the
        # base, or a symlink whose realpath target escapes the base. Never list
        # outside the base.
        raise HTTPException(
            status_code=400,
            detail="requested path is outside the allowed browse root",
        )
    return resolved


def _browse_breadcrumb(target: Path, base: Path) -> list[VaultBrowseBreadcrumbSegment]:
    """Breadcrumb from the base (inclusive) down to ``target``, base-confined."""
    segments: list[VaultBrowseBreadcrumbSegment] = [
        VaultBrowseBreadcrumbSegment(name=base.name or str(base), path=str(base))
    ]
    if target == base:
        return segments
    try:
        rel_parts = target.relative_to(base).parts
    except ValueError:  # pragma: no cover - target is always contained here
        return segments
    current = base
    for part in rel_parts:
        current = current / part
        segments.append(
            VaultBrowseBreadcrumbSegment(name=part, path=str(current))
        )
    return segments


@router.get(
    "/vault/browse",
    response_model=VaultBrowseResponse,
    dependencies=[Depends(require_loopback_or_api_key)],
)
@_scoped_companion_read
def browse_companion_vault_folder(
    path: str = Query("", description="Directory to list (absolute or base-relative)"),
) -> VaultBrowseResponse:
    """Read-only folder listing for the visual vault folder browser (#2565).

    Returns the resolved directory, a base-confined clickable breadcrumb, its
    immediate SUBDIRECTORIES (folders only; each with a server-declared
    ``is_vault`` flag), and the parent dir when still within the base. Browsing
    is confined to the base root and every path is realpath-checked for
    containment — see the path-safety model above. Vault detection reuses the
    runtime's own ``is_vault_root`` marker (``settings/vault.md``), the same
    marker ``vault.select`` validates, so the UI's "Open vs Initialize" verdict
    matches what selecting the folder will actually do.
    """
    base = _resolve_browse_base()
    target = _resolve_browse_target(path, base)

    if not target.is_dir():
        raise HTTPException(status_code=404, detail="not a directory")

    entries: list[VaultBrowseEntry] = []
    truncated = False
    # Iterate lazily and enforce the cap DURING iteration: never materialize +
    # sort the whole directory first, so a very large home/mounted folder can't
    # blow up memory/latency (#2565). The bounded subset is sorted afterwards.
    try:
        for child in target.iterdir():
            name = child.name
            if name.startswith(_BROWSE_EXCLUDE_DIR_PREFIXES):
                # Hidden / dunder folders (.obsidian, .git, __pycache__) are noise
                # in a vault-picker context; skip them like the note browser does.
                continue
            # Re-check containment on the child's REALPATH before following it as a
            # directory or probing its vault marker. child.is_dir() and
            # is_vault_root() follow symlinks, so a symlinked child whose real
            # target escapes the base must be skipped here too — otherwise the
            # listing would expose an entry that direct navigation rejects with a
            # 400, breaking the post-realpath containment contract (#2565).
            try:
                resolved_child = child.resolve()
                if not resolved_child.is_dir():
                    continue  # folders only — never list files
            except (OSError, RuntimeError):
                # RuntimeError: a symlink loop on this child — skip it rather
                # than 500 the whole listing (base can default to '/').
                continue
            if not _is_within_base(resolved_child, base):
                continue  # symlink/junction escaping the browse base
            if len(entries) >= _BROWSE_MAX_ENTRIES:
                truncated = True
                break
            try:
                child_is_vault = is_vault_root(resolved_child)
            except OSError:
                child_is_vault = False
            entries.append(
                VaultBrowseEntry(name=name, path=str(child), is_vault=child_is_vault)
            )
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"cannot list directory: {exc}") from exc
    entries.sort(key=lambda entry: entry.name.lower())

    parent: str | None = None
    if target != base:
        parent_path = target.parent
        if _is_within_base(parent_path, base):
            parent = str(parent_path)

    try:
        target_is_vault = is_vault_root(target)
    except OSError:
        target_is_vault = False

    return VaultBrowseResponse(
        path=str(target),
        base=str(base),
        is_vault=target_is_vault,
        parent=parent,
        breadcrumb=_browse_breadcrumb(target, base),
        entries=entries,
        truncated=truncated,
    )


@router.get("/now", response_model=list[dict])
@_scoped_companion_read
def read_companion_now() -> list[dict]:
    """Glance surface — materialized moments from the Contextual Relevance Engine.

    Pull-only, read-only projection of vault-native moment artifacts. No write, no
    notification, no reach-out: the human pulls this; the system does not interrupt.
    """
    context = _companion_read_vault_context()
    if context.status == "selected" and context.active_vault_path:
        # Reach-out receipts carry their producing binding (MVR-05B4c3): a scoped read
        # shows the nudges stamped with the request binding only; a carrier-free read
        # keeps the legacy view. A scoped read never writes.
        scoped = _SCOPED_COMPANION_READ.get()
        if scoped is not None:
            if scoped.vault_binding_id is None:
                return collect_now_moments(context, include_in_app_nudges=False)
            return collect_now_moments(context, nudge_bindings=(scoped.vault_binding_id,))
        return collect_now_moments(context)
    return []


def _first_vault_runtime() -> tuple[InstanceRegistryRuntime, Path]:
    registry_value = os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip()
    ownership_value = os.getenv("INSTANCE_OWNERSHIP_ROOT", "").strip()
    if not registry_value or not ownership_value:
        raise HTTPException(
            status_code=503,
            detail="first-vault bootstrap requires bound instance registry and ownership state",
        )
    registry_path = Path(registry_value).expanduser().resolve(strict=False)
    if not registry_path.parent.is_dir():
        raise HTTPException(status_code=503, detail="instance registry state is not available")
    runtime = open_api_registry_runtime(
        registry_path,
        ownership_root=Path(ownership_value).expanduser().resolve(strict=False),
        channel=os.getenv("PKM_ENVIRONMENT", "dev"),
    )
    return runtime, registry_path


def _authenticated_principal_id(
    request: Request,
    api_key: str | None,
    registry_path: Path,
) -> str:
    try:
        subject = resolve_auth_subject(request, api_key)
        record = open_local_operator_principal_store(registry_path).require()
        return resolve_principal(
            record,
            subject,
            presented_credential=api_key,
        ).principal_id
    except PrincipalPreflightError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _create_initialized_scoped_selection(
    *,
    request: Request,
    api_key: str | None,
    registry_path: Path,
    binding_id: str,
) -> str:
    try:
        subject = resolve_auth_subject(request, api_key)
        principal_record = open_local_operator_principal_store(registry_path).require()
        service = ActiveContextSelectionService(
            registry_store=VaultRegistryStore(registry_path),
            principal_record=principal_record,
            selection_store=get_selection_store(),
        )
        derived = service.derive(subject, presented_credential=api_key)
        raw_id, _record = service.create(derived=derived, binding_ids=[binding_id])
        return raw_id
    except PrincipalPreflightError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ActiveContextServiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/vault/initialize/bootstrap",
    response_model=VaultInitializeBootstrapResponse,
    dependencies=[Depends(require_loopback_or_api_key)],
)
@compatibility_selector_bridge
def create_vault_initialize_bootstrap(
    req: VaultInitializeRequest,
    request: Request,
    api_key: str | None = Depends(api_key_header),
) -> VaultInitializeBootstrapResponse:
    """Mint the narrow precondition for the fresh no-vault initialize journey."""

    if req.bootstrap_token:
        raise HTTPException(status_code=400, detail="bootstrap endpoint does not accept a token")
    runtime, registry_path = _first_vault_runtime()
    principal_id = _authenticated_principal_id(request, api_key, registry_path)
    store = FirstVaultPreconditionStore(registry_path)
    with runtime.first_vault_bootstrap_lock():
        ownership_in_progress = any(
            lease.channel_id == runtime.layout.channel_id
            and lease.state in {"pending", "active"}
            for lease in runtime.ledger.load().leases.values()
        )
        try:
            token, record = store.issue(
                principal_id=principal_id,
                path=Path(req.path),
                vault_name=req.vault_name,
                machine_role=req.machine_role,
                remember=req.remember,
                confirm=req.confirm,
                snapshot=runtime.registry.load(),
                ownership_in_progress=ownership_in_progress,
            )
        except FirstVaultBootstrapError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VaultInitializeBootstrapResponse(
        bootstrap_token=token,
        expires_at=record.expires_at,
        target_fingerprint=record.target_fingerprint,
        registry_revision=record.registry_revision,
        compatibility_revision=record.compatibility_revision,
    )


@router.post(
    "/vault/initialize",
    response_model=VaultInitializeResponse,
    dependencies=[Depends(require_loopback_or_api_key)],
)
@compatibility_selector_bridge
def initialize_companion_vault(
    req: VaultInitializeRequest,
    request: Request,
    api_key: str | None = Depends(api_key_header),
) -> VaultInitializeResponse:
    target = Path(req.path)
    # Personal-vault-write guard (#2518): initializing writes the settings
    # scaffold INTO the chosen folder. When that folder is already populated
    # (an existing personal Obsidian vault resolves to ``uninitialized`` and is
    # a valid picker target), require an explicit, understood confirmation
    # before the write. A brand-new/missing or empty target initializes
    # friction-free (preserves #2312 AC1). This is a single-actor, in-band
    # proportional guard — the human confirms their own write — not a
    # governance/agent approval loop (#2475). Manager-direct callers (CLI,
    # test-channel bootstrap) are deliberate operator actions and bypass this
    # picker-facing gate.
    runtime: InstanceRegistryRuntime | None = None
    registry_path: Path | None = None
    if req.bootstrap_token:
        runtime, registry_path = _first_vault_runtime()
    elif os.getenv("INSTANCE_VAULT_REGISTRY_PATH", "").strip():
        runtime, registry_path = _first_vault_runtime()

    if req.scoped_selection:
        if registry_path is None:
            raise HTTPException(status_code=503, detail="instance registry is not bound")
        _authenticated_principal_id(request, api_key, registry_path)
        from app.instance.filesystem_identity import FilesystemIdentityError, resolve_filesystem_root_identity

        try:
            target = Path(resolve_filesystem_root_identity(target).canonical_path)
        except FilesystemIdentityError as exc:
            raise HTTPException(
                status_code=409,
                detail="reselection_required: initialization root identity cannot be established",
            ) from exc

    if runtime is not None and registry_path is not None:
        snapshot = runtime.registry.load()
        if req.bootstrap_token or (
            not snapshot.registrations and snapshot.default_vault_binding_id is None
        ):
            principal_id = _authenticated_principal_id(request, api_key, registry_path)
            if not req.bootstrap_token:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "vault_init_bootstrap_required",
                        "message": "Fresh no-vault initialization requires an authenticated bootstrap precondition.",
                    },
                )
            store = FirstVaultPreconditionStore(registry_path)
            try:
                record = store.require(
                    req.bootstrap_token,
                    principal_id=principal_id,
                    path=target,
                    vault_name=req.vault_name,
                    machine_role=req.machine_role,
                    remember=req.remember,
                    confirm=req.confirm,
                    snapshot=snapshot,
                )
                manager = get_vault_manager()

                def initialize() -> VaultInitializationResult:
                    return manager.initialize_vault(
                        target,
                        vault_name=req.vault_name,
                        machine_role=req.machine_role,
                        remember=req.remember,
                    )

                def recover() -> VaultInitializationResult:
                    context = manager.select_vault(target, remember=req.remember)
                    return VaultInitializationResult(context=context)

                registration, result = runtime.initialize_and_register_first_vault(
                    target,
                    precondition=store.runtime_view(record),
                    initialize=initialize,
                    recover=recover,
                )
                # The selection store is intentionally process-ephemeral. An exact retry
                # after the durable first-vault commit therefore mints a fresh scoped
                # selection after recovery; it never repeats content or registry effects.
                context_selection_id = _create_initialized_scoped_selection(
                    request=request,
                    api_key=api_key,
                    registry_path=registry_path,
                    binding_id=registration.vault_binding_id,
                )
                return VaultInitializeResponse(
                    context=_vault_context_response(result.context),
                    created_files=list(result.created_files),
                    skipped_existing_files=list(result.skipped_existing_files),
                    context_selection_id=context_selection_id,
                )
            except FirstVaultBootstrapError as exc:
                status_code = 403 if "principal" in str(exc) else 409
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if not req.confirm:
        existing = existing_init_target_entries(target)
        if existing:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "vault_init_confirmation_required",
                    "message": (
                        f"This folder already contains {len(existing)} item(s). "
                        "Initializing will add a settings/ scaffold to your "
                        "existing vault. Confirm to initialize into it."
                    ),
                    "path": str(target),
                    "existing_entry_count": len(existing),
                    "existing_entries_sample": list(existing[:10]),
                    "requires_confirmation": True,
                },
            )
    result = get_vault_manager().initialize_vault(
        target,
        vault_name=req.vault_name,
        machine_role=req.machine_role,
        remember=req.remember,
    )
    selected = (
        select_companion_vault(
            VaultSelectRequest(path=str(target), remember=req.remember, scoped_selection=True),
            request,
            api_key,
        )
        if req.scoped_selection
        else _vault_context_response(result.context)
    )
    return VaultInitializeResponse(
        context=selected,
        created_files=list(result.created_files),
        skipped_existing_files=list(result.skipped_existing_files),
        context_selection_id=selected.context_selection_id,
    )


@router.post("/vault/reload", response_model=VaultContextResponse)
@compatibility_selector_bridge
def reload_companion_vault() -> VaultContextResponse:
    manager = get_vault_manager()
    context = manager.context
    if context.status == "none":
        context = manager.load_last_active()
    elif context.active_vault_path:
        context = manager.select_vault(Path(context.active_vault_path), remember=False)
    return _vault_context_response(context)


@router.get("/vault/settings", response_model=VaultSettingsResponse)
@_scoped_companion_read
def read_companion_vault_settings() -> VaultSettingsResponse:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return _vault_settings_response(scoped.vault_context)
    manager = _legacy_companion_vault_manager()
    context = manager.context
    if context.status == "none":
        context = manager.load_last_active()
    return _vault_settings_response(context)


@router.post("/vault/settings", response_model=VaultSettingUpdateResponse)
@compatibility_selector_bridge
def update_companion_vault_setting(
    req: VaultSettingUpdateRequest,
    request: Request,
    api_key: str | None = Depends(api_key_header),
) -> VaultSettingUpdateResponse:
    actor = resolve_auth_subject(request, api_key) if req.key in SCREEN_CONTROL_KEYS else "human"
    manager = get_vault_manager()
    # The settings write lands on the process-selected vault *before* the reload
    # below rebinds anything, so pin the selection and durable compatibility
    # binding until the write completes.
    with compatibility_selection_window(), compatibility_write_target_window(
        None, selected_root=_legacy_companion_selected_root
    ):
        context = manager.context
        if context.status != "selected" or not context.active_vault_path:
            raise HTTPException(
                status_code=409,
                detail=f"settings writes require a selected initialized vault; current status is {context.status}",
            )
        service = SettingsService()
        definition = service.registry.get(req.key)
        if definition is None:
            raise HTTPException(status_code=404, detail=f"unknown setting: {req.key}")
        blocked_reason = _setting_blocked_reason(definition, context)
        if blocked_reason:
            raise HTTPException(status_code=403, detail=blocked_reason)
        try:
            updated, _receipt = service.update_setting(
                context, req.key, req.value, surface="api", actor=actor
            )
        except SettingsWriteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    refreshed = manager.select_vault(Path(context.active_vault_path), remember=False)
    return VaultSettingUpdateResponse(
        updated=_setting_value_response(updated),
        settings=_vault_settings_response(refreshed),
    )


def _parse_browse_max_notes() -> int:
    raw = (os.getenv("VAULT_BROWSE_MAX_NOTES") or "").strip()
    try:
        value = int(raw) if raw else 500
    except ValueError:
        return 500
    return value if value > 0 else 500


_BROWSE_MAX_NOTES = _parse_browse_max_notes()


class VaultNoteEntry(BaseModel):
    path: str
    title: str
    size_bytes: int


class VaultNoteListResponse(BaseModel):
    notes: list[VaultNoteEntry]
    vault_identity: VaultIdentityState
    total_count: int


class ScopedVaultNoteEntry(VaultNoteEntry):
    """A note result with the source binding and frozen request generation."""

    vault_binding_id: str
    context_generation: int


class ScopedVaultNoteListResponse(BaseModel):
    notes: list[ScopedVaultNoteEntry]
    context_generation: int
    total_count: int


# Commitments are surfaced from durable vault artefacts (slice 1, #2073), not from any
# ephemeral AgentState. The surface is read/proposal-only: it carries an explicit
# read-only marker and never triggers a commitment write or state transition.
COMMITMENT_SURFACE_SOURCE = "vault.commitment_artefacts"


class CommitmentSurfaceItem(BaseModel):
    commitment_id: str
    kind: str
    state: str
    summary: str | None = None
    target_ref: str | None = None
    source_goal: str | None = None
    # Optional commitment-layer provenance (mirrors the durable record). Absent
    # values stay ``None`` and render as an omitted line — never fabricated.
    waiting_on: str | None = None
    waiting_since: str | None = None
    review_cadence: str | None = None
    last_reviewed: str | None = None
    # Server-computed relative form of ``last_reviewed`` (e.g. "3d ago"). The
    # relative calc lives here, server-side, so the pure HTML render stays
    # clockless. ``None`` when ``last_reviewed`` is absent or unparseable.
    last_reviewed_relative: str | None = None


class CommitmentSurfaceState(BaseModel):
    """Read-only projection of active commitments (next_action / waiting / review_return).

    Mirrors the read-only projection style of the other companion read models
    (``WorkspaceOrientationGuards`` / ``WorkspaceOrientationMemory``): an explicit
    ``read_only`` marker plus an ``authority_role`` of ``derived``. The surface degrades
    honestly — if the durable read fails it reports ``degraded`` with a reason rather than
    a confident empty list that would contradict the durable source (cross-task invariant
    CI-2).
    """

    next: list[CommitmentSurfaceItem] = Field(default_factory=list)
    waiting: list[CommitmentSurfaceItem] = Field(default_factory=list)
    review_return: list[CommitmentSurfaceItem] = Field(default_factory=list)
    read_only: bool = True
    authority_role: str = "derived"
    source: str = COMMITMENT_SURFACE_SOURCE
    degraded: bool = False
    degraded_reason: str | None = None
    # Read-time freshness stamp for the whole surface (ISO-8601, UTC). Drives the
    # "as of …" provenance footer. ``None`` on a degraded read (no confident
    # freshness when the durable source could not be read).
    as_of: str | None = None


class RuntimeState(BaseModel):
    environment_label: str
    api_base_url_label: str
    trace_id: str
    vault_identity: VaultIdentityState
    ingest: IngestBindingResponse
    reorient: dict[str, list[dict[str, str | bool]]] = Field(default_factory=dict)
    resurface: dict[str, list[dict[str, str | list[str] | bool]] | int | bool] = Field(
        default_factory=dict
    )
    commitments: CommitmentSurfaceState = Field(default_factory=CommitmentSurfaceState)


CALIBRATION_REVISIT_SOURCE = "calibration.scheduler"


class CalibrationRevisitState(BaseModel):
    """Read-only projection of the next due decision revisit.

    ``state`` distinguishes a healthy empty result from a degraded read.  The
    latter is intentionally not represented as ``decision_id=None`` alone: an
    unavailable scheduler must never look like confident zero pending work.
    """

    state: Literal["pending", "empty", "degraded"] = "empty"
    decision_id: str | None = None
    decision_object_id: str | None = None
    title: str | None = None
    decided_on: str | None = None
    rung_index: int | None = None
    rung_days: int | None = None
    due_since: str | None = None
    degraded: bool = False
    degraded_reason: str | None = None
    read_only: bool = True
    authority_role: Literal["derived"] = "derived"
    source: str = CALIBRATION_REVISIT_SOURCE


class CanvasState(BaseModel):
    session_id: str | None
    session_state: str | None
    user_present: bool
    can_edit_body: bool
    recovery_needed: bool
    session_log_path: str | None
    undo_available: bool = False
    applied_edit_count: int = 0
    undone_edit_count: int = 0
    session_persistence: str = "in_memory"


class PanelState(BaseModel):
    state: str
    proposal_count: int
    receipt_count: int
    latest_receipt_outcome: str | None
    blocked_reason: str | None
    no_match_reason: str | None
    selectable_options: list[PanelSelectableOption] = Field(default_factory=list)
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    last_response: dict[str, Any] | None = None


class SuggestionsState(BaseModel):
    current_suggestion_state: str | None = None
    server_declared_classification: str | None = None
    pending_receipts: list[dict[str, str]] = Field(default_factory=list)


class ReflectionOfferState(BaseModel):
    label: str
    action: Literal["journaling.reflection.begin"]
    tap_required: Literal[True]


class WorkspaceUpdateCapabilityState(BaseModel):
    available: bool
    state: str
    reason: str
    scope: str = "active_note_body"
    governance_actions_enabled: bool = False
    config_mode: str = "inherited"


class GuardState(BaseModel):
    canvas_enabled: bool
    writeguard_status: str
    update_flow_available: bool
    degraded: bool
    workspace_update: WorkspaceUpdateCapabilityState


class WorkspaceStateResponse(BaseModel):
    artifact: ArtifactState
    runtime: RuntimeState
    canvas: CanvasState
    panel: PanelState
    suggestions: SuggestionsState
    guards: GuardState
    reflection_offer: ReflectionOfferState | None = None
    calibration_revisit: CalibrationRevisitState = Field(default_factory=CalibrationRevisitState)


class CalibrationRevisitDecisionRequest(BaseModel):
    """The four visual-pick outcomes accepted by the revisit card."""

    outcome: OutcomeValue
    note: str | None = None
    rung_index: int | None = Field(default=None, ge=0)
    decision_object_id: str | None = None


class CalibrationRevisitDismissRequest(BaseModel):
    """Stable displayed rung identity for native and enhanced dismiss forms."""

    rung_index: int | None = Field(default=None, ge=0)
    decision_object_id: str | None = None


class EpisodeDebriefReviewRequest(BaseModel):
    """One explicit human disposition; there is no timeout or implicit accept."""

    disposition: Literal["accepted", "dismissed"]


class EpisodeDebriefListResponse(BaseModel):
    fresh: list[dict[str, Any]]
    read_only: Literal[True] = True


class EpisodeDebriefReviewResponse(BaseModel):
    debrief_id: str
    episode_id: str
    review_state: Literal["reviewed", "archived"]
    authority_state: str
    receipt: str
    changed: bool


class CalibrationRevisitActionResponse(BaseModel):
    status: Literal["answered", "dismissed"]
    decision_id: str
    rung_index: int
    receipt: dict[str, Any] | None = None


class ReflectionStartRequest(BaseModel):
    note_path: str
    for_date: datetime.date | None = None


class ReflectionStartResponse(BaseModel):
    state: Literal["started"] = "started"
    note_path: str
    session_id: str
    session_log_path: str
    opening_turn: str


ORIENTATION_CONTRACT_VERSION = "workspace_orientation.v1"
ORIENTATION_OPEN_LOOPS_CAP = 8
ORIENTATION_NOTABLE_CHANGES_CAP = 8
ORIENTATION_RESURFACE_CANDIDATES_CAP = 5
ORIENTATION_MUTATION_INTENTS_CAP = 3
ORIENTATION_SOURCE_REFS_PER_ITEM_CAP = 3
ORIENTATION_STALE_AFTER_SECONDS = 300
ORIENTATION_MEMORY_INTENT_TRACE_EVENT_TYPE = "orientation.memory_candidate_intent.emitted.v1"
ORIENTATION_MEMORY_INTENT_TRACE_PATH_ENV = "MEMORY_INTENT_TRACE_PATH"
ORIENTATION_MEMORY_INTENT_TARGET_QUEUE = "agent_memory.review_queue"
ORIENTATION_MEMORY_INTENT_HANDOFF_HINT = "panel_governance_review"


_MEMORY_CANDIDATE_REVIEW_QUEUE = MemoryCandidateReviewQueue()
_MEMORY_REVIEW_DECISION_STORE = ReviewDecisionStore()


class WorkspaceOrientationScope(BaseModel):
    kind: Literal["workspace"] = "workspace"
    artifact_ref: dict[str, str | None] | None = None
    vault_id: str
    channel: str


class WorkspaceOrientationCaps(BaseModel):
    open_loops: int = ORIENTATION_OPEN_LOOPS_CAP
    notable_changes: int = ORIENTATION_NOTABLE_CHANGES_CAP
    resurface_candidates: int = ORIENTATION_RESURFACE_CANDIDATES_CAP
    mutation_intents: int = ORIENTATION_MUTATION_INTENTS_CAP
    source_refs_per_item: int = ORIENTATION_SOURCE_REFS_PER_ITEM_CAP


class WorkspaceOrientationMeta(BaseModel):
    contract_version: str = ORIENTATION_CONTRACT_VERSION
    as_of: str
    trace_id: str
    freshness: str
    stale_after: str
    degraded_reasons: list[str] = Field(default_factory=list)
    caps: WorkspaceOrientationCaps = Field(default_factory=WorkspaceOrientationCaps)


class WorkspaceOrientationSourceRef(BaseModel):
    kind: str
    ref: str
    label: str | None = None


class WorkspaceOrientationMemory(BaseModel):
    pending_candidate_count: int = 0
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationArtifactRef(BaseModel):
    artifact_uuid: str | None = None
    logical_ref: str | None = None
    title: str | None = None


class WorkspaceOrientationLeavePointSourceRef(BaseModel):
    kind: str | None = None
    trace_id: str | None = None


class WorkspaceOrientationLeavePoint(BaseModel):
    status: Literal["absent", "present", "stale", "artifact_missing", "degraded"] = "absent"
    artifact_ref: WorkspaceOrientationArtifactRef = Field(default_factory=WorkspaceOrientationArtifactRef)
    captured_at: str | None = None
    last_session_id: str | None = None
    authority_role: Literal["operational_trace_pointer", "derived_runtime_projection"] = "derived_runtime_projection"
    source_ref: WorkspaceOrientationLeavePointSourceRef = Field(default_factory=WorkspaceOrientationLeavePointSourceRef)


class WorkspaceOrientationOpenLoop(BaseModel):
    id: str
    label: str
    status: str
    handoff_hint: str
    artifact_ref: dict[str, str | None] | None = None
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationNotableChange(BaseModel):
    id: str
    label: str
    summary: str
    changed_at: str | None = None
    artifact_ref: dict[str, str | None] | None = None
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationResurfaceCandidate(BaseModel):
    id: str
    label: str
    why_now: str
    signal_labels: list[str] = Field(default_factory=list)
    artifact_ref: dict[str, str | None] | None = None
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationResurface(BaseModel):
    candidates: list[WorkspaceOrientationResurfaceCandidate] = Field(default_factory=list)


class WorkspaceOrientationGovernance(BaseModel):
    pending_proposal_count: int
    pending_receipt_count: int
    latest_receipt_outcome: str | None = None
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationGuards(BaseModel):
    read_only: bool = True
    runtime_posture: str
    degraded: bool
    reasons: list[str] = Field(default_factory=list)
    authority_role: str = "derived"
    source_ref: WorkspaceOrientationSourceRef


class WorkspaceOrientationMutationIntent(BaseModel):
    intent_id: str
    kind: Literal["MemoryCandidate"] = "MemoryCandidate"
    target_queue: str = ORIENTATION_MEMORY_INTENT_TARGET_QUEUE
    handoff_hint: str = ORIENTATION_MEMORY_INTENT_HANDOFF_HINT
    reason: str
    authority_role: Literal["reference"] = "reference"
    source_ref: WorkspaceOrientationSourceRef
    threshold_signals: list[str] = Field(default_factory=list)
    trace_id: str


class WorkspaceOrientationRecentsAnchor(BaseModel):
    """Server-declared most-recently-edited Find/recency projection.

    Explicitly NOT a leave_point and NOT a continuity claim.  The UI renders
    this as a labeled Find sub-affordance ("Open your most recent note") and
    must omit it when the field is absent.  Declared by the runtime on the
    orientation payload per WORKSPACE_ORIENTATION_CONTRACT.md §recents_anchor.
    """

    note_path: str
    """Browser-safe runtime-relative note path for /workspace?note_path=..."""
    display_label: str
    """Display label derived from the note's first H1 or its filename stem."""


class WorkspaceOrientationResponse(BaseModel):
    scope: WorkspaceOrientationScope
    meta: WorkspaceOrientationMeta
    leave_point: WorkspaceOrientationLeavePoint | None = None
    open_loops: list[WorkspaceOrientationOpenLoop] = Field(default_factory=list)
    notable_changes: list[WorkspaceOrientationNotableChange] = Field(default_factory=list)
    resurface: WorkspaceOrientationResurface
    memory: WorkspaceOrientationMemory
    governance: WorkspaceOrientationGovernance
    guards: WorkspaceOrientationGuards
    mutation_intents: list[WorkspaceOrientationMutationIntent] = Field(default_factory=list)
    recents_anchor: WorkspaceOrientationRecentsAnchor | None = None


class WorkspaceBodyUpdateRequest(BaseModel):
    active_note_path: str
    target_note_path: str
    new_body: str
    content_hash: str | None = None


class WorkspaceBodyUpdateResponse(BaseModel):
    ok: bool
    state: str
    note_path: str
    reason: str | None = None
    content_hash_before: str
    content_hash_after: str


class VaultReceiptState(BaseModel):
    receipt_id: str
    trace_id: str | None = None
    action_id: str | None = None
    action_type: str | None = None
    artifact_uuid: str | None = None
    artifact_path: str | None = None
    path: str | None = None
    requested_by: str | None = None
    approved_by: str | None = None
    status: str
    timestamp: str
    state: str
    # Receipts v2 display fields (#3363) — additive, optional. Declared by the
    # projection (app/receipts/artifact_receipts.py) with documented fallbacks;
    # without these declarations pydantic would silently drop the keys at
    # model_validate and the vault-browser payload would never carry them.
    display_verb: str | None = None
    run_key: str | None = None
    run_label: str | None = None
    target_absolute: str | None = None


class VaultAgentMemoryPostureItemState(BaseModel):
    candidate_id: str
    title: str
    status: Literal["pending", "promoted", "rejected", "revised"]
    review_state: str
    memory_type: str
    inferred: bool
    source_refs: list[str] = Field(default_factory=list)
    derived_from: str | None = None
    generated_by: str | None = None
    revision_of: str | None = None


class VaultAgentMemoryPostureState(BaseModel):
    source: Literal["agent_memory.review_queue"] = "agent_memory.review_queue"
    authority: Literal["non_authoritative"] = "non_authoritative"
    state: Literal[
        "no_agent_memory",
        "pending",
        "promoted",
        "rejected",
        "revised",
        "mixed",
    ]
    counts: dict[str, int]
    items: list[VaultAgentMemoryPostureItemState] = Field(default_factory=list)


class VaultBrowserNoteState(BaseModel):
    note_path: str
    title: str
    zone: str
    # Zone projection envelope (#1488): where this zone came from, so the UI can distinguish a
    # durable frontmatter zone from a path-derived runtime projection. Additive to ``zone``.
    zone_source: str = "unavailable"
    zone_authority_role: str = "unavailable"
    zone_provenance: str = "unavailable"
    zone_degradation: str = "frontmatter_absent"
    # Normalized artifact metadata (server-owned; client never parses YAML)
    uuid: str | None = None
    kind: str | None = None
    review_state: str | None = None
    trust: str | None = None
    origin: str | None = None
    source_ref: str | None = None
    created: str | None = None
    updated: str | None = None
    frontmatter_valid: bool = False
    missing_required_fields: list[str] = Field(default_factory=list)
    receipts: list[VaultReceiptState] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    agent_memory_posture: VaultAgentMemoryPostureState | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class VaultBrowserPaginationState(BaseModel):
    mode: Literal["cursor"] = "cursor"
    cursor: str | None = None
    next_cursor: str | None = None
    previous_cursor: str | None = None
    page_size: int
    returned_notes: int
    total_filtered_notes: int
    has_next: bool
    has_previous: bool


class VaultNestedRootState(BaseModel):
    """A nested initialized vault root surfaced as a selectable boundary (#2313).

    Nested vault roots appear in the parent browser as drill-in targets, NOT as
    merged notes — their (possibly private) contents never surface through the
    parent's note listing. ``note_path`` is the vault-relative folder path of the
    child root; ``name`` is the folder name for display.
    """

    note_path: str
    name: str
    kind: Literal["nested_vault_root"] = "nested_vault_root"


class VaultBrowserStateResponse(BaseModel):
    notes: list[VaultBrowserNoteState]
    query: str
    total_notes: int
    filtered_notes: int
    state: Literal["ready", "partial"] = "ready"
    degraded_reason: Literal["note_read_failed"] | None = None
    unreadable_notes: int = 0
    read_only: bool = True
    vault_identity: VaultIdentityState
    identity_available: bool
    active_filters: dict[str, list[str]] = Field(default_factory=dict)
    pagination: VaultBrowserPaginationState
    # Nested initialized vault roots under the selected vault, surfaced as
    # selectable boundaries (drill-in) and never merged into ``notes`` (#2313).
    nested_vault_roots: list[VaultNestedRootState] = Field(default_factory=list)


class VaultLinkIndexResponse(BaseModel):
    """Complete, read-only listing of active-vault note paths for link resolution.

    The Companion UI seeds its ``VaultLinkResolver`` from ``note_paths`` so that
    vault-internal wikilinks resolve and navigate (#1431). Unlike the vault
    browser, this is **not** paginated/filtered — it is the full link index. The
    resolver expands each path into its lookup keys (full path, stem path, name,
    stem); the server returns the raw paths so the UI never reads the filesystem.
    """

    note_paths: list[str]
    total_notes: int
    truncated: bool = False
    read_only: bool = True
    vault_identity: VaultIdentityState
    identity_available: bool


class VaultRelatedScopeState(BaseModel):
    note_path: str
    artifact_uuid: str | None = None


class VaultRelatedSignalState(BaseModel):
    signal: str
    value: str
    weight: int
    provenance: str


class VaultRelatedResultState(BaseModel):
    note_path: str
    title: str
    artifact_uuid: str | None = None
    kind: str | None = None
    zone: str | None = None
    data_mode: str = "read_only"
    ranking_score: int
    ranking_signals: list[VaultRelatedSignalState]


class VaultRelatedResponse(BaseModel):
    scope: VaultRelatedScopeState
    results: list[VaultRelatedResultState]
    read_only: bool = True
    data_mode: str = "read_only"
    vault_identity: VaultIdentityState
    identity_available: bool


class VaultBrowserQueueReviewRequest(BaseModel):
    note_path: str | None = None
    artifact_uuid: str | None = None


class VaultBrowserQueueReviewResponse(BaseModel):
    intent_id: str
    proposal_id: str
    artifact_id: str
    artifact_uuid: str | None = None
    note_path: str
    state: Literal["pending_intent"] = "pending_intent"
    action_type: Literal["note_lifecycle"] = "note_lifecycle"
    operation: Literal["queue_review"] = "queue_review"
    receipt_state: Literal["pending_intent_not_durable_receipt"] = (
        "pending_intent_not_durable_receipt"
    )
    execution_path: Literal["/api/panel/confirm"] = "/api/panel/confirm"
    data_mode: Literal["governance_write"] = "governance_write"
    requires_confirmation: bool = True
    requires_receipt: bool = True
    # Position in the inspect -> queue -> confirm -> receipt operational loop.
    # Queueing leaves the item staged and pending confirmation; no durable
    # receipt exists until the governed Panel confirmation path runs.
    loop_stage: Literal["queued_pending_confirmation"] = "queued_pending_confirmation"


def _truthy_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _safe_environment_label() -> str:
    raw = (
        os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or os.getenv("PKM_ENVIRONMENT")
        or os.getenv("CHANNEL")
        or os.getenv("PKM_CHANNEL")
        or ""
    ).strip().lower()
    if raw in {"dev", "test", "prod"}:
        return raw
    return "unknown"


def _safe_api_label() -> str:
    return (os.getenv("COMPANION_API_BASE_URL_LABEL") or "local-dev").strip() or "local-dev"


def _configured_vault_name() -> str | None:
    """Return the operator-configured vault name from settings, if any.

    Vault identity is a first-class, hot-reloadable setting
    (``instance.vault.name``). Reading it here means a renamed or switched vault
    takes effect on the next request with no restart, and it is the seam where
    future multi-vault selection will resolve the active vault.
    """
    try:
        from app.settings.runtime import get_settings_bundle

        bundle = get_settings_bundle()
    except Exception:
        return None
    vault = getattr(getattr(bundle, "instance", None), "vault", None)
    name = getattr(vault, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _vault_identity_state(
    vault_root: Path, *, context_snapshot: VaultContext | None = None
) -> VaultIdentityState:
    raw_channel = (
        os.getenv("PKM_ENVIRONMENT")
        or os.getenv("CHANNEL")
        or os.getenv("PKM_CHANNEL")
        or ""
    ).strip().lower()
    channel = raw_channel if raw_channel in {"dev", "test", "prod"} else "unknown"
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        # A scoped read names its own bound vault. The process-wide settings
        # name, host-root hint and VAULT_ROOT describe the legacy selection
        # and would mislabel another binding.
        bound = scoped.vault_context
        matches = bound.status == "selected" and scoped.root == vault_root.expanduser().resolve()
        return VaultIdentityState(
            vault_name=bound.active_vault_name or vault_root.name or str(vault_root),
            channel=channel,
            provenance="active_context",
            vault_id=bound.active_vault_id if matches else None,
            local_instance_id=bound.local_instance_id if matches else None,
        )
    # Optional read-side binding for local presentation state. A name is not
    # identity: different selected vaults can have the same display name.
    # Do not heal, select or require a new startup field merely to expose it.
    try:
        context = context_snapshot
        matches = (
            context is not None
            and context.status == "selected"
            and context.active_vault_path is not None
            and Path(context.active_vault_path).expanduser().resolve() == vault_root.expanduser().resolve()
        )
        vault_id = context.active_vault_id if matches else None
        local_instance_id = context.local_instance_id if matches else None
    except Exception:
        context, vault_id, local_instance_id = None, None, None

    # A configured vault name is authoritative. It survives the container's
    # host-VAULT_ROOT-vs-/app/vault path divergence that previously mislabeled a
    # correctly-mounted vault as `fallback`/`vault`.
    configured_name = _configured_vault_name()
    if configured_name:
        return VaultIdentityState(
            vault_name=configured_name,
            channel=channel,
            provenance="settings",
            vault_id=vault_id,
            local_instance_id=local_instance_id,
        )

    # In the container the vault is bound at /app/vault, so neither VAULT_ROOT's
    # basename nor the selected-context name (also derived from /app/vault)
    # recovers the operator's real vault name — both collapse to the generic
    # "vault". VAULT_HOST_ROOT carries the real host path (e.g. …/Niflheim),
    # written by export_runtime_env.sh to survive that divergence (issue #2141),
    # so prefer its basename before falling back to path-derived identity.
    host_root_raw = os.getenv("VAULT_HOST_ROOT", "").strip()
    if host_root_raw:
        host_name = Path(host_root_raw).name
        if host_name and host_name != "vault":
            return VaultIdentityState(
                vault_name=host_name,
                channel=channel,
                provenance="host_root",
                vault_id=vault_id,
                local_instance_id=local_instance_id,
            )

    if context is None:
        try:
            context = _legacy_companion_vault_manager().context
        except Exception:
            context = None
    if (
        context is not None
        and context.status == "selected"
        and context.active_vault_path
    ):
        try:
            selected_root = Path(context.active_vault_path).expanduser().resolve()
            resolved_root = vault_root.expanduser().resolve()
        except Exception:
            selected_root = Path(context.active_vault_path).expanduser()
            resolved_root = vault_root.expanduser()
        if selected_root == resolved_root:
            return VaultIdentityState(
                vault_name=context.active_vault_name or vault_root.name or str(vault_root),
                channel=channel,
                provenance="selected",
                vault_id=vault_id,
                local_instance_id=local_instance_id,
            )

    # No configured name and no host-root hint: infer identity from the
    # VAULT_ROOT path as before.
    vault_root_raw = _legacy_vault_root_env_value()
    vault_name = vault_root.name or str(vault_root)
    if not vault_root_raw:
        provenance = "default"
    else:
        try:
            env_path = Path(vault_root_raw).resolve()
            provenance = "env" if env_path == vault_root.resolve() else "fallback"
        except Exception:
            provenance = "fallback"
    return VaultIdentityState(
        vault_name=vault_name,
        channel=channel,
        provenance=provenance,
    )


def _scoped_ingest_binding_state(scoped: _ScopedCompanionRead) -> IngestBindingResponse:
    """Watcher status for the request binding only (MVR-05B4b).

    The heartbeat is one process-wide fact naming one root. It is compared with the
    request binding's root and reported as bound only for that same root. Any other
    outcome is "unbound" with no watcher path, so a heartbeat naming another binding
    is never published, and process-wide rebind state is omitted.
    """

    if scoped.root is None:
        return IngestBindingResponse(
            state="unavailable",
            bound=False,
            detail="no vault binding is selected for this request",
        )
    try:
        status = ingest_binding_status(selected_vault_path=str(scoped.root))
    except Exception:
        logger.warning("ingest binding status check failed", exc_info=True)
        # Same visible degradation as the legacy branch: a failed probe must reach
        # the operator as ``unbound`` (the renderer warns on it), not be hidden.
        return IngestBindingResponse(
            state="unbound",
            bound=False,
            detail="ingest binding status could not be determined",
        )
    if status.is_bound:
        return IngestBindingResponse(
            state="bound",
            bound=True,
            detail="watcher/worker are bound to this vault",
            watcher_vault_path=status.watcher_vault_path,
        )
    return IngestBindingResponse(
        state="unbound",
        bound=False,
        detail="the watcher/worker are not confirmed bound to this vault",
    )


def _ingest_binding_state(vault_root: Path) -> IngestBindingResponse:
    """Report whether the watcher/worker are actually bound to ``vault_root``.

    Never raises — a heartbeat read failure degrades to ``"unbound"`` rather
    than breaking the workspace/capture response (#3119: making the gap
    visible must not introduce a new outage of its own).
    """

    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        return _scoped_ingest_binding_state(scoped)
    try:
        status = ingest_binding_status(selected_vault_path=str(vault_root))
    except Exception:
        logger.warning("ingest binding status check failed", exc_info=True)
        return IngestBindingResponse(
            state="unbound",
            bound=False,
            detail="ingest binding status could not be determined",
            watcher_vault_path=None,
        )
    return IngestBindingResponse(
        state=status.state,
        bound=status.is_bound,
        detail=status.detail,
        watcher_vault_path=status.watcher_vault_path,
        rebind_schema=status.rebind_schema,
        rebind_phase=status.rebind_phase,
        rebind_desired_revision=status.rebind_desired_revision,
        rebind_applied_revision=status.rebind_applied_revision,
        rebind_lifecycle_posture=status.rebind_lifecycle_posture,
        rebind_failure_posture=status.rebind_failure_posture,
    )


def _list_vault_notes(vault_root: Path, q: str = "") -> list[VaultNoteEntry]:
    if not vault_root.exists():
        return []
    q_lower = q.strip().casefold()
    notes: list[VaultNoteEntry] = []
    for path, rel in _iter_vault_note_files(vault_root):
        try:
            parts = PurePosixPath(rel).parts
            if any(p.startswith(_BROWSE_EXCLUDE_DIR_PREFIXES) for p in parts):
                continue
            if q_lower and q_lower not in rel.casefold():
                body_preview = path.read_text(encoding="utf-8", errors="replace")
                title = _extract_title(body_preview, fallback=path.stem)
                _, parsed_body = _split_frontmatter(body_preview)
                if q_lower not in title.casefold() and q_lower not in parsed_body.casefold():
                    continue
            else:
                body_preview = path.read_text(encoding="utf-8", errors="replace")
                title = _extract_title(body_preview, fallback=path.stem)
            notes.append(VaultNoteEntry(path=rel, title=title, size_bytes=path.stat().st_size))
            if len(notes) >= _BROWSE_MAX_NOTES:
                break
        except Exception:
            continue
    return notes


@router.get(
    "/vault/notes",
    response_model=VaultNoteListResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def list_vault_notes(
    q: str = Query("", description="Optional case-insensitive literal filter by title, path, or parsed body"),
) -> VaultNoteListResponse | VaultSelectionRequiredResponse:
    vault_root = _active_companion_vault_root_or_picker()
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    notes = _list_vault_notes(vault_root, q=q)
    return VaultNoteListResponse(
        notes=notes,
        vault_identity=_vault_identity_state(vault_root),
        total_count=len(notes),
    )


@router.get("/vault/notes/scoped", response_model=ScopedVaultNoteListResponse)
def list_scoped_vault_notes(
    q: str = Query("", description="Optional case-insensitive literal filter by title, path, or parsed body"),
    context: ActiveContextSetV1 = Depends(require_scoped_read_context),
) -> ScopedVaultNoteListResponse | JSONResponse:
    """Read each selected binding without consulting the global vault manager."""

    registry_path = (os.getenv("INSTANCE_VAULT_REGISTRY_PATH") or "").strip()
    if not registry_path:
        # The dependency normally prevents this; retain a bounded response if
        # process configuration changes between resolution and the read seam.
        raise HTTPException(status_code=503, detail="instance registry is not bound on this process")
    try:
        read_window = context_bound_read_window(
            context,
            registry_store=VaultRegistryStore(Path(registry_path).expanduser().resolve(strict=False)),
        )
    except ContextBoundReadError as exc:
        raise HTTPException(status_code=409, detail="active_context_read_unavailable") from exc

    notes: list[ScopedVaultNoteEntry] = []
    try:
        with read_window as roots:
            for source in roots:
                for note in _list_vault_notes(source.root, q=q):
                    notes.append(
                        ScopedVaultNoteEntry(
                            **note.model_dump(),
                            vault_binding_id=source.vault_binding_id,
                            context_generation=source.context_generation,
                        )
                    )
                    if len(notes) >= _BROWSE_MAX_NOTES:
                        break
                if len(notes) >= _BROWSE_MAX_NOTES:
                    break
            response = ScopedVaultNoteListResponse(
                notes=notes,
                context_generation=context.generation,
                total_count=len(notes),
            )
            # Serialize before releasing the shared effect lease; otherwise a
            # revocation can complete between filesystem read and publication.
            payload = JSONResponse(content=response.model_dump(mode="json"))
            if len(context.source_bindings) == 1:
                try:
                    precondition = issue_compatibility_precondition(
                        binding_id=context.source_bindings[0].vault_binding_id,
                        principal_id=context.principal_context.principal_id,
                        registry=VaultRegistryStore(
                            Path(registry_path).expanduser().resolve(strict=False)
                        ),
                    )
                except RegistryError as exc:
                    # The scoped read path remains usable before the optional
                    # compatibility-rebind bridge is installed.  A migrated
                    # mutation can only use a precondition minted after that
                    # bridge exists, so omit the advisory header here.
                    if str(exc) != "settings rebind record is not installed":
                        raise
                else:
                    payload.headers[HEADER_COMPATIBILITY_PRECONDITION] = precondition
            return payload
    except ContextBoundReadError as exc:
        raise HTTPException(status_code=409, detail="active_context_read_unavailable") from exc


def _validate_workspace_note_path(note_path_raw: str) -> str:
    # Strip any URL fragment / section anchor — the canonical note identity never
    # includes a "#section" suffix; a leaked anchor must not turn a valid edit
    # into a confusing 404 (#1447). Obsidian note filenames cannot contain '#'.
    note_path_raw = (note_path_raw or "").split("#", 1)[0]
    candidate = PurePosixPath(note_path_raw)
    if (
        not note_path_raw
        or note_path_raw.startswith("/")
        or ".." in candidate.parts
        or candidate.as_posix() in {"", "."}
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_note_path",
                "message": "note_path must be a relative runtime note path",
                "trace_id": uuid4().hex,
            },
        )
    return candidate.as_posix()


def _validate_workspace_markdown_note_path(note_path_raw: str) -> str:
    safe_note_path = _validate_workspace_note_path(note_path_raw)
    if not safe_note_path.endswith(".md"):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "not_a_note_file",
                "message": "Body updates are restricted to markdown note files (.md)",
            },
        )
    return safe_note_path


def _find_workspace_note(vault_root: Path, safe_note_path: str) -> Path | None:
    """Resolve a validated note path while preserving direct lookup latency.

    Workspace reads are restricted to markdown notes. The direct O(1) lookup
    replaced an earlier ``rglob("*.md")`` scan that was implicitly
    markdown-only; without this suffix guard a read such as
    ``note_path=attachments/private.txt`` would surface arbitrary non-note vault
    content (the GET read path validates with ``_validate_workspace_note_path``,
    not the ``.md``-enforcing validator used by write endpoints).
    """
    if not safe_note_path.endswith(".md"):
        return None
    root_real = os.path.realpath(vault_root)
    target_real = os.path.realpath(os.path.join(root_real, safe_note_path))
    if not target_real.startswith(root_real + os.sep):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "path_escape",
                "message": "Resolved note path is outside the vault.",
            },
        )
    if not os.path.isfile(target_real):
        return None
    # Nested-vault boundary (#2313): even on a direct read-by-path, a note owned
    # by a deeper nested vault root must NOT be served through the parent-selected
    # vault — otherwise a caller who knows/guesses a child-vault-relative path
    # bypasses the enumeration prune and reads (or edits) a private child note.
    # Resolve to not-found so the parent acts as if the child subtree does not
    # exist (the confidentiality invariant; this also gates the read-then-write
    # workspace path, not just listings).
    selected_root = Path(root_real)
    if nearest_enclosing_vault_root(Path(target_real), search_root=selected_root) != selected_root:
        return None
    return Path(target_real)


def _vault_relative(path: Path, vault_root: Path) -> str | None:
    try:
        return path.relative_to(vault_root).as_posix()
    except ValueError:
        return None


def _owning_vault_root(note_path: Path, *, selected_root: Path) -> Path | None:
    """Resolve a note's owning vault = its nearest enclosing vault root (#2313).

    The selected root is the floor of the search; a deeper nested vault root that
    encloses the note owns it instead. Returns ``None`` when the note is not
    contained within ``selected_root``. Thin wrapper over
    ``app.vault.manager.nearest_enclosing_vault_root`` so the read surface owns a
    single owning-vault identity seam.
    """
    return nearest_enclosing_vault_root(note_path, search_root=selected_root)


def _iter_vault_note_files(
    vault_root: Path,
    *,
    on_file_error: Callable[[str], None] | None = None,
) -> "Iterator[tuple[Path, str]]":
    """Yield ``(absolute_path, vault_relative_posix)`` for the SELECTED vault only.

    Nested-vault boundary (#2313): the enumeration of a parent vault STOPS at any
    nested initialized vault root strictly below ``vault_root``. A folder is a
    vault root iff it carries the ``settings/vault.md`` marker
    (``is_vault_root``); the selected ``vault_root`` itself carries the marker but
    is never pruned (it is the floor). A private child vault's subtree is treated
    as if it does not exist, so its notes never surface through the parent's read
    surfaces (the primary confidentiality invariant).

    Efficiency: this prunes during traversal with ``os.walk`` + in-place
    ``dirs[:]`` pruning, so a pruned child-vault subtree is never descended into
    (one ``stat`` per directory, no per-note ancestor rescan). This replaces a
    full ``rglob('*.md')`` scan that ignored vault boundaries and would have
    enumerated the entire tree before filtering.
    """
    root_str = str(vault_root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        # Prune in place: do not descend into nested vault roots (deeper markers)
        # or hidden/dot directories. Sorting keeps traversal deterministic.
        kept: list[str] = []
        for name in dirnames:
            if name.startswith("."):
                continue
            child = Path(dirpath) / name
            # Only DEEPER nested roots are boundaries; the selected root is the
            # floor and is never itself a child dir encountered here.
            if is_vault_root(child):
                continue
            kept.append(name)
        dirnames[:] = sorted(kept)
        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            candidate = Path(dirpath) / filename
            # os.walk prunes nested-vault *directories*, but a .md *symlink* in the
            # parent can point into a pruned child vault (or outside the selected
            # vault) and read_text() would follow it — leaking the child note
            # through the parent's enumeration even though the direct /workspace
            # read now rejects the same real target. Gate symlinks on real-path
            # ownership so only parent-owned notes are yielded (#2313). Non-symlink
            # files are parent-owned by construction (child dirs already pruned).
            if on_file_error is None:
                candidate_is_symlink = candidate.is_symlink()
            else:
                try:
                    candidate_is_symlink = stat.S_ISLNK(candidate.lstat().st_mode)
                except (OSError, UnicodeError):
                    # The browser must not read a candidate whose ownership
                    # check is unavailable. Report it, then keep healthy peers.
                    safe_path = _vault_relative(candidate, vault_root)
                    if safe_path is not None:
                        on_file_error(safe_path)
                    continue
            if candidate_is_symlink:
                try:
                    real = candidate.resolve()
                except OSError:
                    continue
                if nearest_enclosing_vault_root(real, search_root=vault_root) != vault_root.resolve():
                    continue
            safe_path = _vault_relative(candidate, vault_root)
            if safe_path is None:
                continue
            yield candidate, safe_path


def _iter_nested_vault_roots(vault_root: Path) -> "Iterator[str]":
    """Yield vault-relative posix paths of nested vault roots directly bounding
    the selected vault's enumeration (#2313).

    These are the deeper initialized vault roots whose subtrees the parent
    enumeration prunes. They are surfaced to the picker/browser as selectable
    boundaries (drill-in targets), NOT merged into the parent's note listing.
    Only the topmost nested root on each branch is reported — a vault nested
    inside an already-pruned child is the child's concern, not the parent's.
    """
    root_str = str(vault_root)
    for dirpath, dirnames, _filenames in os.walk(root_str):
        kept: list[str] = []
        for name in sorted(dirnames):
            if name.startswith("."):
                continue
            child = Path(dirpath) / name
            if is_vault_root(child):
                safe_path = _vault_relative(child, vault_root)
                if safe_path is not None:
                    yield safe_path
                # Do not descend past a nested boundary.
                continue
            kept.append(name)
        dirnames[:] = kept


def _active_canvas_session(safe_note_path: str, vault_root: Path) -> object | None:
    for session in canvas_module._sessions.values():
        session_note_path = _vault_relative(Path(session.note_path), vault_root)
        if session_note_path == safe_note_path:
            return session
    return None


def _canvas_state(safe_note_path: str, vault_root: Path, canvas_enabled: bool) -> CanvasState:
    session = _active_canvas_session(safe_note_path, vault_root)
    if session is None:
        return CanvasState(
            session_id=None,
            session_state=None,
            user_present=False,
            can_edit_body=False,
            recovery_needed=False,
            session_log_path=None,
        )

    log_path = _vault_relative(Path(session.log_path), vault_root)
    applied_edits = getattr(canvas_module, "_edit_history", {}).get(session.session_id, [])
    undone_edits = getattr(canvas_module, "_undone_history", {}).get(session.session_id, [])
    undo_available = _undo_available_for_session(session=session, applied_edits=applied_edits)
    return CanvasState(
        session_id=session.session_id,
        session_state="active",
        user_present=canvas_enabled,
        can_edit_body=canvas_enabled,
        recovery_needed=False,
        session_log_path=log_path,
        undo_available=undo_available,
        applied_edit_count=len(applied_edits),
        undone_edit_count=len(undone_edits),
    )


def _undo_available_for_session(*, session: object, applied_edits: list[object]) -> bool:
    if not applied_edits:
        return False
    latest = applied_edits[-1]
    try:
        current_body = canvas_module._note_body(Path(session.note_path))
    except Exception:
        return False
    return current_body == getattr(latest, "body_after", None)


_PanelBindingView = tuple[bool, str | None]


def _panel_binding_view() -> _PanelBindingView:
    """(has_state, binding) for the panel proposal / idempotency stores.

    A carrier-free request reads the legacy view (``binding=None``). A scoped
    request reads exactly its own binding's state (MVR-05B4c2); a zero-binding
    selection owns no state. A scoped read never consults an entry keyed only by
    artifact id, and never writes.
    """

    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is None:
        return True, None
    if scoped.vault_binding_id is None:
        return False, None
    return True, scoped.vault_binding_id


def _proposal_count_for_artifact(artifact_id: str | None, *, binding: str | None = None) -> int:
    if artifact_id is None:
        return 0
    return confirm_module._proposal_store.count_for_artifact(artifact_id, binding=binding)


def _panel_state(
    artifact_id: str | None,
    selectable_options: list[PanelSelectableOption] | None = None,
) -> PanelState:
    options = list(selectable_options or [])
    # The proposal and idempotency stores are keyed by the producing binding
    # (MVR-05B4c2): a scoped panel shows the request binding's state only, even when
    # another binding holds state for the same artifact id.
    has_state, binding = _panel_binding_view()
    proposal_count = (
        _proposal_count_for_artifact(artifact_id, binding=binding) if has_state else 0
    )
    selectable_count = sum(1 for option in options if option.selectable)
    responses = confirm_module._idempotency_store.responses_for(binding) if has_state else []
    relevant = [resp for resp in responses if resp.artifact_id == artifact_id]
    latest = relevant[-1] if relevant else None
    blocked_reason = None
    latest_outcome = None
    if latest is not None:
        latest_outcome = latest.outcome
        if latest.block_reason is not None:
            blocked_reason = latest.block_reason.message
    if blocked_reason:
        state = "blocked"
    elif proposal_count or selectable_count:
        state = "proposals-staged"
    elif latest is not None and latest.receipt is not None and latest.status in {"executed", "logged"}:
        state = "receipt-displayed"
    else:
        state = "idle"
    staged = confirm_module._proposal_store.items_for(binding) if has_state else []
    proposal_rows = []
    for proposal_id, proposal in staged:
        if proposal.artifact_id != artifact_id:
            continue
        intent = proposal.intent_event
        actions = [action for action in intent.payload.actions if action.checked]
        created_at: str | None
        try:
            created_at = datetime.datetime.fromtimestamp(
                proposal.proposed_at, tz=datetime.timezone.utc,
            ).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, OverflowError, OSError):
            created_at = None
        proposal_rows.append({
            "proposal_id": proposal_id,
            "artifact_id": proposal.artifact_id,
            "description": "; ".join(action.label for action in actions) or intent.payload.panel.instruction,
            "status": "staged",
            "created_at": created_at,
            "lane": "governed",
            "governed": True,
            "proposal_origin": proposal.proposal_origin,
            "affordances": {"confirm": True, "reject": True},
            "evidence": {
                "trigger_summary": intent.payload.panel.instruction,
                "action_class": actions[0].mapping.intent_type if actions and actions[0].mapping else "",
                "cognition_route": intent.source.component,
            },
            "block_reason": None,
        })
    return PanelState(
        state=state,
        proposal_count=proposal_count + selectable_count,
        receipt_count=len(relevant),
        latest_receipt_outcome=latest_outcome,
        blocked_reason=blocked_reason,
        no_match_reason=None,
        selectable_options=options,
        proposals=proposal_rows,
        last_response=latest.model_dump(mode="json") if latest is not None else None,
    )


def _writeguard_status() -> str:
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed("companion.workspace.read")
    except WritesBlockedError:
        return "blocked"
    except Exception:
        return "unknown"
    return "ok"


def _workspace_update_capability(
    *,
    canvas_enabled: bool,
    writeguard_status: str,
) -> WorkspaceUpdateCapabilityState:
    raw = os.getenv("COMPANION_WORKSPACE_UPDATE_ENABLED")
    explicit = raw is not None
    if explicit:
        config_enabled = raw.strip().lower() in {"1", "true", "yes", "on"}
    else:
        # Backwards-compatible fallback when older clients only reason about Canvas.
        config_enabled = canvas_enabled

    if not canvas_enabled:
        return WorkspaceUpdateCapabilityState(
            available=False,
            state="disabled",
            reason="canvas_disabled",
            config_mode="explicit" if explicit else "inherited",
        )
    if not config_enabled:
        return WorkspaceUpdateCapabilityState(
            available=False,
            state="disabled",
            reason="disabled_by_config" if explicit else "disabled_by_canvas_policy",
            config_mode="explicit" if explicit else "inherited",
        )
    if writeguard_status == "blocked":
        return WorkspaceUpdateCapabilityState(
            available=False,
            state="disabled",
            reason="writeguard_blocked",
            config_mode="explicit" if explicit else "inherited",
        )
    if writeguard_status == "unknown":
        return WorkspaceUpdateCapabilityState(
            available=False,
            state="degraded",
            reason="writeguard_unknown",
            config_mode="explicit" if explicit else "inherited",
        )

    return WorkspaceUpdateCapabilityState(
        available=True,
        state="available",
        reason="explicit_dev_config" if explicit else "canvas_inherited",
        config_mode="explicit" if explicit else "inherited",
    )


def _relative_days_ago(iso_date: str | None, *, today: datetime.date) -> str | None:
    """Render an ISO date as a short relative string (e.g. ``"3d ago"``).

    Server-side so the pure HTML render stays clockless. Returns ``None`` when the
    input is absent or unparseable — an unknown freshness is omitted, never guessed.
    A future date (clock skew / typo) is clamped to ``"today"`` rather than shown
    as a negative age.
    """
    if not iso_date:
        return None
    try:
        parsed = datetime.date.fromisoformat(iso_date.strip())
    except ValueError:
        return None
    days = (today - parsed).days
    if days <= 0:
        return "today"
    if days == 1:
        return "1d ago"
    return f"{days}d ago"


def _commitment_surface_item(
    record: CommitmentRecord, *, today: datetime.date
) -> CommitmentSurfaceItem:
    return CommitmentSurfaceItem(
        commitment_id=record.commitment_id,
        kind=record.commitment_kind,
        state=record.state,
        summary=record.summary,
        target_ref=record.target_ref,
        source_goal=record.source_goal,
        waiting_on=record.waiting_on,
        waiting_since=record.waiting_since,
        review_cadence=record.review_cadence,
        last_reviewed=record.last_reviewed,
        last_reviewed_relative=_relative_days_ago(record.last_reviewed, today=today),
    )


def _commitment_surface_state(vault_root: Path) -> CommitmentSurfaceState:
    """Read-only commitment surface for the companion workspace state (#2074).

    Reads exclusively from the durable vault artefacts (slice 1's ``load_commitments``),
    never from ephemeral ``AgentState``, and projects active commitments through the
    domain query ``query_next_and_waiting_commitments`` for next/waiting. The
    ``review_return`` bucket is surfaced by commitment *kind* among still-active
    (non-``done``) records, because ``review_return`` is a commitment kind rather than a
    state in the query projection.

    Degrades honestly: any failure to read the durable source returns a surface marked
    ``degraded`` with a reason instead of a confident empty list (cross-task invariant
    CI-2). Strictly read-only — no write or state transition is triggered here.
    """
    context = VaultContext(
        status="selected",
        active_vault_id=os.getenv("VAULT_ID") or None,
        active_vault_name=vault_root.name,
        active_vault_path=str(vault_root),
    )
    try:
        records = load_commitments(vault_context=context)
    except Exception as exc:  # durable read failed — degrade, never claim "no commitments"
        logger.warning("commitment surface degraded: durable read failed: %s", exc)
        return CommitmentSurfaceState(
            degraded=True,
            degraded_reason="durable_read_failed",
        )

    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.date()
    projection = query_next_and_waiting_commitments(records)
    review_return = [
        record
        for record in records
        if record.commitment_kind == "review_return" and record.state != "done"
    ]
    return CommitmentSurfaceState(
        next=[_commitment_surface_item(r, today=today) for r in projection.next_items],
        waiting=[_commitment_surface_item(r, today=today) for r in projection.waiting_items],
        review_return=[_commitment_surface_item(r, today=today) for r in review_return],
        # Read-time freshness for the "as of …" footer. Stamped only on a healthy
        # read; a degraded read returns above with as_of left None.
        as_of=now.isoformat(timespec="seconds"),
    )


def _companion_vault_binding_id() -> str:
    """Return the binding that owns the active companion read/write target."""

    scoped = _SCOPED_COMPANION_READ.get()
    return (scoped.vault_binding_id if scoped is not None else None) or COMPATIBILITY_BINDING_ID


def _calibration_revisit_state(
    vault_root: Path,
    *,
    vault_binding_id: str | None = None,
) -> CalibrationRevisitState:
    """Project CAL-02's due revisit into the workspace response.

    The scheduler is a durable read boundary.  Any failure is explicit
    ``degraded`` state so the Companion UI cannot silently present an empty
    card when it was unable to inspect the vault or receipt ledgers.
    """

    try:
        due = due_revisits(
            vault_root=vault_root,
            vault_binding_id=vault_binding_id or _companion_vault_binding_id(),
        )
    except Exception as exc:  # pragma: no cover - defensive runtime boundary
        logger.warning("calibration revisit read degraded: %s", exc)
        return CalibrationRevisitState(
            state="degraded",
            degraded=True,
            degraded_reason="scheduler_unavailable",
        )

    if not due:
        return CalibrationRevisitState(state="empty")

    # CAL-02 normally returns one due rung per decision.  Keep the response
    # deterministic if several decisions are due by selecting the oldest
    # rung first and using the durable UUID as a stable tie-breaker.
    pending = min(
        due,
        key=lambda item: (item.due_since, str(item.decision_uuid)),
    )
    return CalibrationRevisitState(
        state="pending",
        decision_id=str(pending.decision_uuid),
        decision_object_id=str(pending.decision_object_id),
        title=pending.title,
        decided_on=pending.decided_on.isoformat(),
        rung_index=pending.rung_index,
        rung_days=pending.rung_days,
        due_since=pending.due_since.isoformat(),
    )


def _calibration_revisit_for_decision(
    decision_id: str,
    *,
    vault_root: Path,
    vault_binding_id: str | None = None,
    rung_index: int | None = None,
    decision_object_id: str | None = None,
) -> RevisitDue | tuple[str, dict[str, Any]]:
    """Resolve one displayed rung, including an idempotent replay.

    The client carries the rung it rendered.  If a prior answer/dismissal has
    already advanced the scheduler, return that durable action instead of
    recomputing the next rung and stamping it accidentally.
    """

    binding_id = vault_binding_id or _companion_vault_binding_id()

    try:
        due = due_revisits(vault_root=vault_root, vault_binding_id=binding_id)
    except Exception as exc:  # durable read failed before a mutation
        logger.warning("calibration revisit lookup degraded: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "error": "calibration_revisit_unavailable",
                "message": "The pending revisit could not be read; no action was recorded.",
            },
        ) from exc
    candidate_for_decision: RevisitDue | None = None
    for candidate in due:
        if decision_id in {
            str(candidate.decision_uuid),
            str(candidate.decision_object_id),
        }:
            candidate_for_decision = candidate
            break

    outcomes = iter_outcome_receipts(vault_root)
    dismissals = iter_revisit_dismissals(vault_root)

    def existing_action() -> tuple[str, dict[str, Any]] | None:
        if rung_index is None:
            return None
        for record in outcomes:
            if (
                str(record.get("decision_uuid")) == decision_id
                and record.get("rung_index") == rung_index
                and (
                    decision_object_id is None
                    or str(record.get("decision_object_id")) == decision_object_id
                )
            ):
                return ("answered", record)
        for record in dismissals:
            if (
                str(record.get("decision_uuid")) == decision_id
                and record.get("rung_index") == rung_index
                and (
                    decision_object_id is None
                    or str(record.get("decision_object_id")) == decision_object_id
                )
            ):
                return ("dismissed", record)
        return None

    replay = existing_action()
    if replay is not None:
        # A durable action wins even if a stale scheduler projection still
        # reports the same rung as pending.
        return replay

    if candidate_for_decision is not None:
        if decision_object_id is not None and str(candidate_for_decision.decision_object_id) != decision_object_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "calibration_revisit_stale",
                    "message": "The displayed revisit no longer identifies the active decision.",
                },
            )
        # The original Issue body keeps rung_index optional for the first
        # native form submission.  Once the ladder has advanced, however, an
        # identity-free retry cannot distinguish "retry rung 0" from "answer
        # the newly due rung 1".  Fail closed and require the displayed
        # identity rather than silently stamping the next rung.
        if rung_index is None and candidate_for_decision.rung_index > 0:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "calibration_revisit_identity_required",
                    "message": "The displayed rung identity is required to retry this revisit.",
                },
            )
        if rung_index is None or rung_index == candidate_for_decision.rung_index:
            return candidate_for_decision
        raise HTTPException(
            status_code=409,
            detail={
                "error": "calibration_revisit_stale",
                "message": "The displayed revisit rung is no longer pending.",
            },
        )

    if replay is not None:
        return replay
    raise HTTPException(
        status_code=404,
        detail={
            "error": "calibration_revisit_not_found",
            "message": "No pending revisit exists for this decision.",
        },
    )


def _request_orientation_signals() -> OrientationSignals | None:
    """Orientation runtime signals for this request's binding (MVR-05B4c4).

    A carrier-free read keeps the process-wide signals; a scoped read gets only its
    binding's ingest runs, outbox events and queue rows. A healthy zero-binding
    selection has no binding to scope to and returns ``None`` (degraded).
    """

    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is None:
        return get_orientation_signals()
    if scoped.vault_binding_id is None:
        return None
    return get_orientation_signals(scoped.vault_binding_id)


def _reorient_state(signals: OrientationSignals | None = None) -> dict[str, list[dict[str, str | bool]]]:
    def item(
        label: str,
        *,
        source_link: str = "runtime:orientation",
        panel_handoff: bool = False,
    ) -> dict[str, str | bool]:
        return {
            "label": label,
            "source_link": source_link,
            "panel_handoff": panel_handoff,
        }

    try:
        if signals is None:
            signals = _request_orientation_signals()
        if signals is None:
            raise RuntimeError("no binding to scope orientation signals to")
        frame = build_orientation_frame(signals=signals)
    except Exception:
        return {
            "facts": [],
            "inferences": [],
            "candidates": [],
            "stale_context": [
                item(
                    "Orientation runtime unavailable; Reorient metadata is degraded.",
                    source_link="runtime:orientation#unavailable",
                )
            ],
            "recent_deltas": [],
            "open_loops": [],
        }

    open_loops = [
        item(loop, panel_handoff=True)
        for loop in frame.explanation.open_items
        if not loop.startswith("No unresolved")
    ]
    candidates = [
        item(intent, panel_handoff=True)
        for intent in frame.mutation_intents
    ]
    if not candidates:
        candidates = [
            item(
                "No direct action candidate is staged by the orientation runtime.",
                panel_handoff=False,
            )
        ]
    return {
        "facts": [
            item(frame.explanation.leave_point),
        ],
        "inferences": [
            item(frame.frame),
        ],
        "candidates": candidates,
        "stale_context": [
            item(
                "No stale context marker is present in the current orientation runtime snapshot.",
            )
        ],
        "recent_deltas": [
            item(frame.explanation.notable_change),
        ],
        "open_loops": open_loops,
    }


def _resurface_state(
    safe_note_path: str, signals: OrientationSignals | None = None
) -> dict[str, list[dict[str, str | list[str] | bool]] | int | bool]:
    if signals is None:
        signals = _request_orientation_signals()
    if signals is None:
        return {"candidates": [], "scarce_count": 0, "more_held_back": False}
    evaluation = evaluate_resurfacing_candidates(signals=signals)
    candidates: list[dict[str, str | list[str] | bool]] = []
    for candidate in evaluation.candidates:
        candidate_signals = candidate.why_now.signals
        source_link = _safe_resurface_source_link(candidate.candidate_id)
        signal_labels = [f"{signal.name}={signal.value}" for signal in candidate_signals]
        candidates.append(
            {
                "candidate_id": candidate.candidate_id,
                "label": candidate.label,
                "why_now": candidate.why_now.explanation,
                "relation_to_active_artifact": (
                    f"Runtime resurfacing signal evaluated while {safe_note_path} is active."
                ),
                "source_link": source_link,
                "signal_labels": signal_labels,
                "pinned": candidate.pinned,
            }
        )
    return {
        "candidates": candidates,
        "scarce_count": evaluation.scarce_count,
        "more_held_back": evaluation.more_held_back,
    }


def _safe_resurface_source_link(candidate_id: str) -> str:
    if candidate_id == "resurface-worker-queue":
        return "status.worker_queue"
    if candidate_id in {"resurface-pending-promotions", "resurface-new-activity"}:
        return "status.events"
    return "runtime:resurfacing"


def _orientation_iso(dt: datetime.datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat().replace("+00:00", "Z")


def _orientation_source_ref(kind: str, ref: str, label: str | None = None) -> WorkspaceOrientationSourceRef:
    return WorkspaceOrientationSourceRef(kind=kind, ref=ref, label=label)


def _orientation_memory_review_queue() -> MemoryCandidateReviewQueue:
    _MEMORY_CANDIDATE_REVIEW_QUEUE.configure_reconciliation(
        decision_store=_memory_review_decision_store(),
        vault_context=_memory_review_vault_context(),
        channel=_memory_review_channel(),
    )
    return _MEMORY_CANDIDATE_REVIEW_QUEUE


def _scoped_memory_review_queue(scoped: _ScopedCompanionRead) -> MemoryCandidateReviewQueue:
    """The request binding's own review-queue entries, as a detached read-only copy.

    A scoped read never reconfigures, writes to, or reads unstamped or
    other-binding entries of the process-wide queue (MVR-05B4c1). A zero-binding
    selection owns no entries.
    """

    if scoped.vault_binding_id is None:
        return MemoryCandidateReviewQueue()
    return _MEMORY_CANDIDATE_REVIEW_QUEUE.snapshot_for_binding(scoped.vault_binding_id)


def _memory_review_decision_store() -> ReviewDecisionStore:
    return _MEMORY_REVIEW_DECISION_STORE


def _memory_review_vault_context() -> VaultContext:
    context = _companion_read_vault_context()
    if context.active_vault_id or context.active_vault_path:
        return context
    try:
        _legacy_configured_vault_root(environment=active_environment())
    except VaultRootMisconfiguredError as exc:
        return VaultContext(
            status="missing",
            active_vault_path=str(exc.configured_path),
            validation_error=str(exc),
        )
    return VaultContext(status="none")


def _memory_review_selection_required_response(
    context: VaultContext,
) -> VaultSelectionRequiredResponse | None:
    if context.status == "selected" and (
        context.active_vault_id or context.active_vault_path
    ):
        return None
    if context.status == "missing" and context.active_vault_path:
        return _vault_selection_required_response(
            VaultRootMisconfiguredError("VAULT_ROOT", Path(context.active_vault_path))
        )
    if context.active_vault_path:
        return _no_vault_selection_required_response(
            configured_vault_root=Path(context.active_vault_path),
        )
    try:
        configured = _legacy_configured_vault_root(environment=active_environment())
    except VaultRootMisconfiguredError as exc:
        return _vault_selection_required_response(exc)
    return _no_vault_selection_required_response(configured_vault_root=configured)


def _memory_review_channel() -> str:
    return (
        os.getenv("PKM_ENVIRONMENT")
        or os.getenv("CHANNEL")
        or os.getenv("PKM_CHANNEL")
        or "default"
    ).strip() or "default"


def _orientation_memory_summary() -> WorkspaceOrientationMemory:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None:
        pending = len(_scoped_memory_review_queue(scoped).pending())
    else:
        pending = len(_orientation_memory_review_queue().pending())
    return WorkspaceOrientationMemory(
        pending_candidate_count=pending,
        source_ref=_orientation_source_ref(
            "agent_memory.review_queue",
            ORIENTATION_MEMORY_INTENT_TARGET_QUEUE,
            "memory candidate review queue",
        ),
    )


def _orientation_item_id(prefix: str, index: int) -> str:
    return f"{prefix}-{index + 1}"


def _orientation_leave_point(
    signals: OrientationSignals,
    *,
    frame_label: str | None,
    identity: VaultIdentityState,
    vault_root: Path,
    vault_binding_id: str | None = None,
) -> WorkspaceOrientationLeavePoint:
    # A scoped read keys the cursor by binding and opens it read-only (MVR-05B4c4).
    projection = latest_leave_point_projection(
        vault_id=identity.vault_name,
        channel=identity.channel,
        vault_root=vault_root,
        derived_label=frame_label,
        derived_at=_orientation_iso(signals.ingestion.last_run_at),
        vault_binding_id=vault_binding_id,
    )
    return WorkspaceOrientationLeavePoint(
        status=projection.status,
        artifact_ref=WorkspaceOrientationArtifactRef(
            artifact_uuid=projection.artifact_ref.artifact_uuid,
            logical_ref=projection.artifact_ref.logical_ref,
            title=projection.artifact_ref.title,
        ),
        captured_at=projection.captured_at,
        last_session_id=projection.last_session_id,
        authority_role=projection.authority_role,
        source_ref=WorkspaceOrientationLeavePointSourceRef(
            kind=projection.source_ref.kind,
            trace_id=projection.source_ref.trace_id,
        ),
    )


def _orientation_open_loops(open_items: list[str]) -> list[WorkspaceOrientationOpenLoop]:
    loops: list[WorkspaceOrientationOpenLoop] = []
    unresolved_items = [
        label
        for label in open_items
        if not label.startswith("No unresolved")
    ][:ORIENTATION_OPEN_LOOPS_CAP]
    for index, label in enumerate(unresolved_items):
        loops.append(
            WorkspaceOrientationOpenLoop(
                id=_orientation_item_id("open-loop", index),
                label=label,
                status="open",
                handoff_hint="panel",
                source_ref=_orientation_source_ref(
                    "runtime_signal",
                    "orientation.open_items",
                    "orientation open items",
                ),
            )
        )
    return loops


def _orientation_notable_changes(
    signals: OrientationSignals,
    *,
    label: str,
) -> list[WorkspaceOrientationNotableChange]:
    return [
        WorkspaceOrientationNotableChange(
            id="notable-change-1",
            label=label,
            summary=label,
            changed_at=_orientation_iso(signals.ingestion.last_run_at),
            source_ref=_orientation_source_ref(
                "runtime_signal",
                "orientation.notable_change",
                "orientation notable change",
            ),
        )
    ][:ORIENTATION_NOTABLE_CHANGES_CAP]


def _orientation_resurface_source_ref(candidate_id: str) -> WorkspaceOrientationSourceRef:
    source_link = _safe_resurface_source_link(candidate_id)
    kind = "runtime_signal" if source_link.startswith("status.") else "derived"
    return _orientation_source_ref(kind, source_link, "resurfacing signal")


def _orientation_resurface_candidates(signals: OrientationSignals) -> list[WorkspaceOrientationResurfaceCandidate]:
    evaluation = evaluate_resurfacing_candidates(signals=signals)
    candidates: list[WorkspaceOrientationResurfaceCandidate] = []
    for candidate in evaluation.candidates[:ORIENTATION_RESURFACE_CANDIDATES_CAP]:
        signal_labels = [
            f"{signal.name}={signal.value}"
            for signal in candidate.why_now.signals[:ORIENTATION_SOURCE_REFS_PER_ITEM_CAP]
        ]
        candidates.append(
            WorkspaceOrientationResurfaceCandidate(
                id=candidate.candidate_id,
                label=candidate.label,
                why_now=candidate.why_now.explanation,
                signal_labels=signal_labels,
                source_ref=_orientation_resurface_source_ref(candidate.candidate_id),
            )
        )
    return candidates


_ORIENTATION_MEMORY_SIGNAL_CATEGORIES = {
    "pending_promotions": "promotion_backlog",
    "promote_created_total": "promotion_backlog",
    "promotion_executed_total": "promotion_backlog",
    "worker_queue_pending": "worker_queue",
    "watcher_runs_24h": "watcher_activity",
    "promote_created_24h": "promotion_activity",
}


def _orientation_memory_signal_category(signal_label: str) -> str | None:
    signal_name = signal_label.split("=", 1)[0].strip()
    return _ORIENTATION_MEMORY_SIGNAL_CATEGORIES.get(signal_name)


def _orientation_memory_threshold_signals(
    candidate: WorkspaceOrientationResurfaceCandidate,
) -> list[str]:
    threshold_signals: list[str] = []
    seen: set[str] = set()
    for signal_label in candidate.signal_labels:
        category = _orientation_memory_signal_category(signal_label)
        if category is None or category in seen:
            continue
        seen.add(category)
        threshold_signals.append(signal_label)
        if len(threshold_signals) >= ORIENTATION_SOURCE_REFS_PER_ITEM_CAP:
            break
    return threshold_signals


def _orientation_memory_intent_trace_path() -> Path:
    configured = (os.getenv(ORIENTATION_MEMORY_INTENT_TRACE_PATH_ENV) or "").strip()
    if configured:
        return Path(configured)
    return Path("runtime") / "orientation-memory-intents.jsonl"


def _append_orientation_memory_intent_trace(
    intent: WorkspaceOrientationMutationIntent,
    *,
    emitted_at: datetime.datetime,
) -> None:
    trace_path = _orientation_memory_intent_trace_path()
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "event_type": ORIENTATION_MEMORY_INTENT_TRACE_EVENT_TYPE,
        "event_id": f"{intent.intent_id}:{intent.trace_id}",
        "trace_id": intent.trace_id,
        "source_ref": intent.source_ref.model_dump(),
        "threshold_signals": list(intent.threshold_signals),
        "intent_id": intent.intent_id,
        "emitted_at": _orientation_iso(emitted_at) or emitted_at.isoformat(),
        "target_queue": intent.target_queue,
    }
    with trace_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _orientation_memory_mutation_intents(
    candidates: list[WorkspaceOrientationResurfaceCandidate],
    *,
    trace_id: str,
    emitted_at: datetime.datetime,
) -> list[WorkspaceOrientationMutationIntent]:
    if _SCOPED_COMPANION_READ.get() is not None:
        # A scoped read is read authority only: it must not append the
        # process-global intent trace (scoped mutations stay sealed until 05C).
        return []
    intents: list[WorkspaceOrientationMutationIntent] = []
    for candidate in candidates:
        if len(intents) >= ORIENTATION_MUTATION_INTENTS_CAP:
            break
        threshold_signals = _orientation_memory_threshold_signals(candidate)
        if len(threshold_signals) < 2:
            continue
        if not candidate.authority_role or not candidate.source_ref.ref:
            continue
        intent = WorkspaceOrientationMutationIntent(
            intent_id=f"memory-candidate-intent-{candidate.id}",
            reason=(
                "Review queue handoff suggested by multiple independent runtime "
                "signals; orientation carries references only and creates no candidate."
            ),
            source_ref=candidate.source_ref,
            threshold_signals=threshold_signals,
            trace_id=trace_id,
        )
        _append_orientation_memory_intent_trace(intent, emitted_at=emitted_at)
        intents.append(intent)
    return intents


def _orientation_governance_summary() -> WorkspaceOrientationGovernance:
    # Computed from the request binding's own proposal / idempotency state
    # (MVR-05B4c2); the carrier-free view is unchanged.
    has_state, binding = _panel_binding_view()
    proposals = confirm_module._proposal_store.items_for(binding) if has_state else []
    receipt_values = (
        confirm_module._idempotency_store.responses_for(binding) if has_state else []
    )
    latest = receipt_values[-1] if receipt_values else None
    latest_outcome = getattr(latest, "outcome", None) if latest is not None else None
    source_kind = "receipt" if receipt_values else "runtime_signal"
    source_ref = "panel.receipts" if receipt_values else "panel.governance_summary"
    return WorkspaceOrientationGovernance(
        pending_proposal_count=len(proposals),
        pending_receipt_count=len(receipt_values),
        latest_receipt_outcome=latest_outcome,
        source_ref=_orientation_source_ref(
            source_kind,
            source_ref,
            "governance summary",
        ),
    )


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _orientation_recents_anchor(vault_root: Path) -> WorkspaceOrientationRecentsAnchor | None:
    """Return the server-declared most-recently-edited Find/recency projection.

    Scans vault_root recursively for .md files and picks the one with the
    greatest mtime.  Deterministic tiebreak: path sort (ascending) when
    multiple notes share the same mtime, so the lexicographically first path
    wins.  Returns None when the vault is empty or unreadable.

    This is a Find/recency projection only — NOT a leave_point and NOT a
    continuity claim.  The display_label is derived from the note's first H1
    heading or its filename stem.

    Human-notes only: files under the system directory (VAULT_SYSTEM_DIR_REL,
    which contains companion notes and other machine-generated artefacts) are
    excluded.  Files under the Design-Handoff ``settings/`` directory
    (``vault.md``, ``local.md`` and the rest of the scaffold) are excluded for
    the same reason — they are machine configuration, never human notes. Since
    the orientation entry projection now only runs for an *initialized* vault
    (#2653), which always carries that scaffold, surfacing a settings file as
    "your most recent note" would otherwise be a real production mis-projection.
    The vault layout note (``vault.layout.md``, #3120/#3133) is excluded by its
    reserved name too: it is machine configuration authored under the system
    folder on init, so it must never surface as a human note even when the
    resolved system-dir boundary and the note's on-disk folder disagree (e.g. a
    ``VAULT_SYSTEM_DIR_REL`` override that points elsewhere than the packaged
    default system folder). Excluding by name keeps this a security-boundary
    guard, not a folder-alignment assumption (#3134).
    Notes whose only available label is a bare UUID stem (no H1 heading) are also
    excluded — a UUID is an internal identity marker, not a human-meaningful
    label.
    """
    system_dir_rel = resolve_vault_system_dir_rel_or_default(vault_root)
    try:
        vault_root_resolved = vault_root.resolve(strict=True)
    except Exception:
        return None
    system_dir_abs = vault_root / system_dir_rel
    system_dir_resolved = (vault_root / system_dir_rel).resolve(strict=False)
    # The committed Design-Handoff settings scaffold is machine config, not a
    # human note (mirrors the system-dir exclusion above).
    settings_dir_abs = vault_root / SETTINGS_DIR_NAME
    settings_dir_resolved = settings_dir_abs.resolve(strict=False)

    def _is_relative_to(path: Path, parent: Path) -> bool:
        try:
            path.relative_to(parent)
            return True
        except ValueError:
            return False

    candidates: list[tuple[float, str, Path, Path]] = []
    try:
        for path, _safe in _iter_vault_note_files(vault_root):
            try:
                if not path.is_file():
                    continue
                # The vault layout note is machine config, never a human note.
                # Exclude it by its reserved name so the resolved-system-dir
                # boundary and the note's actual on-disk folder need not agree
                # (#3134).
                if path.name == LAYOUT_NOTE_NAME:
                    continue
                if _is_relative_to(path, system_dir_abs):
                    continue
                if _is_relative_to(path, settings_dir_abs):
                    continue
                resolved_path = path.resolve(strict=True)
                if not _is_relative_to(resolved_path, vault_root_resolved):
                    continue
                if _is_relative_to(resolved_path, system_dir_resolved):
                    continue
                if _is_relative_to(resolved_path, settings_dir_resolved):
                    continue
                candidates.append((resolved_path.stat().st_mtime, str(path), path, resolved_path))
            except Exception:
                continue
    except Exception:
        return None
    if not candidates:
        return None

    # Deterministic order: newest first; for equal mtime, path sort wins.
    for _, _, path, resolved_path in sorted(candidates, key=lambda item: (-item[0], item[1])):
        try:
            body = resolved_path.read_text(encoding="utf-8", errors="replace")
            label = _extract_title(body, fallback=path.stem)
        except Exception:
            continue
        # Skip labels that are bare UUIDs and continue to the next valid human note.
        if _UUID_RE.match(label):
            continue
        note_path = str(path.relative_to(vault_root))
        return WorkspaceOrientationRecentsAnchor(note_path=note_path, display_label=label)
    return None


def _orientation_identity(vault_root: Path) -> VaultIdentityState:
    return _vault_identity_state(vault_root)


def _orientation_error(trace_id: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "error": "runtime_unavailable",
            "message": message,
            "trace_id": trace_id,
            "contract_version": ORIENTATION_CONTRACT_VERSION,
        },
    )


_ARTIFACT_REQUIRED_FIELDS = ("uuid",)
_ARTIFACT_OPTIONAL_FIELDS = (
    "kind",
    "review_state",
    "trust",
    "origin",
    "source_ref",
    "created",
    "updated",
)


def _zone_projection_envelope(
    *, zone: str, path_derived_zone: str, frontmatter_zone_used: bool, frontmatter_invalid: bool
) -> dict:
    """Describe where an artifact's ``zone`` came from per the #1488 topology decision.

    Every topology-derived Vault Browser field must carry ``source`` / ``authority_role`` /
    ``provenance`` / ``degradation`` so a durable, human-authored zone is distinguishable from a
    path-derived fallback (``docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md`` → "Runtime topology authority
    decision (#1488)"). This is additive metadata over the existing source — no new topology source.
    """
    if frontmatter_zone_used:
        return {
            "zone_source": "frontmatter.zone",
            "zone_authority_role": "durable_vault_metadata",
            "zone_provenance": "frontmatter.zone",
            "zone_degradation": "none",
        }
    degradation = "frontmatter_invalid" if frontmatter_invalid else "frontmatter_absent"
    if not zone:
        # Neither frontmatter nor a path segment yielded a zone — never fabricate one.
        return {
            "zone_source": "unavailable",
            "zone_authority_role": "unavailable",
            "zone_provenance": "unavailable",
            "zone_degradation": degradation,
        }
    return {
        "zone_source": "vault_path_segment",
        "zone_authority_role": "runtime_projection",
        "zone_provenance": f"vault_path[0]={path_derived_zone}",
        "zone_degradation": degradation,
    }


def _parse_note_artifact_metadata(body: str, *, path_derived_zone: str) -> dict:
    """Parse frontmatter from a note body and return normalized artifact metadata.

    Server-side only — clients must never parse raw YAML.
    Returns a dict with all VaultBrowserNoteState metadata fields populated.
    Missing YAML or malformed YAML → frontmatter_valid=False + missing_required_fields.
    The ``zone_*`` envelope describes the zone source/authority/provenance/degradation (#1488).
    """
    fm_inner, _ = _split_frontmatter(body)
    if fm_inner is None:
        return {
            "uuid": None,
            "kind": None,
            "zone": path_derived_zone,
            **_zone_projection_envelope(
                zone=path_derived_zone,
                path_derived_zone=path_derived_zone,
                frontmatter_zone_used=False,
                frontmatter_invalid=False,
            ),
            "review_state": None,
            "trust": None,
            "origin": None,
            "source_ref": None,
            "created": None,
            "updated": None,
            "frontmatter_valid": False,
            "missing_required_fields": list(_ARTIFACT_REQUIRED_FIELDS),
        }

    try:
        fm: dict = yaml.safe_load(fm_inner) or {}
        if not isinstance(fm, dict):
            fm = {}
        parse_error = False
    except Exception:
        fm = {}
        parse_error = True

    uuid_val = fm.get("uuid")
    normalized_uuid = _str_or_none(uuid_val)
    missing = ["uuid"] if normalized_uuid is None else []
    frontmatter_valid = not parse_error and not missing

    fm_zone = fm.get("zone")
    frontmatter_zone_used = bool(fm_zone)
    zone = str(fm_zone).strip() if fm_zone else path_derived_zone

    return {
        "uuid": normalized_uuid,
        "kind": _str_or_none(fm.get("kind")),
        "zone": zone,
        **_zone_projection_envelope(
            zone=zone,
            path_derived_zone=path_derived_zone,
            frontmatter_zone_used=frontmatter_zone_used,
            frontmatter_invalid=parse_error,
        ),
        "review_state": _str_or_none(fm.get("review_state")),
        "trust": _str_or_none(fm.get("trust")),
        "origin": _str_or_none(fm.get("origin")),
        "source_ref": _str_or_none(fm.get("source_ref")),
        "created": _timestamp_str_or_none(fm.get("created")),
        "updated": _timestamp_str_or_none(fm.get("updated")),
        "frontmatter_valid": frontmatter_valid,
        "missing_required_fields": missing if not parse_error else list(_ARTIFACT_REQUIRED_FIELDS),
    }


def _str_or_none(val: object) -> str | None:
    if val is None:
        return None
    if isinstance(val, (datetime.datetime, datetime.date)):
        return val.isoformat()
    s = str(val).strip()
    return s if s else None


def _timestamp_str_or_none(val: object) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return _format_timestamp_datetime(val)
    if isinstance(val, datetime.date):
        return val.isoformat()
    s = str(val).strip()
    if not s:
        return None
    return _normalize_timestamp_string(s)


def _normalize_timestamp_string(value: str) -> str:
    if not any(separator in value for separator in ("T", "t", " ")):
        return value
    parse_value = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.datetime.fromisoformat(parse_value)
    except ValueError:
        return value
    if parsed.tzinfo is not None and parsed.utcoffset() != datetime.timedelta(0):
        return value
    return _format_timestamp_datetime(parsed)


def _format_timestamp_datetime(value: datetime.datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.isoformat()
    if value.utcoffset() != datetime.timedelta(0):
        return value.isoformat()
    utc_value = value.astimezone(datetime.timezone.utc)
    iso_value = utc_value.isoformat()
    return f"{iso_value[:-6]}Z" if iso_value.endswith("+00:00") else iso_value


def _zone_for_path(note_path: str) -> str:
    parts = PurePosixPath(note_path).parts
    return parts[0] if parts else "root"


def _is_hidden_browser_path(safe_path: str) -> bool:
    parts = PurePosixPath(safe_path).parts
    return any(part.startswith(".") for part in parts[:-1])



def _safe_vault_browse_max_notes() -> int:
    raw = os.getenv("VAULT_BROWSE_MAX_NOTES")
    if raw is None:
        return 250
    try:
        parsed = int(raw.strip())
    except (TypeError, ValueError):
        return 250
    return max(1, min(parsed, 1000))


_FILTER_FIELDS = ("kind", "zone", "review_state", "trust")


def _note_matches_filters(note: VaultBrowserNoteState, filters: dict[str, list[str]]) -> bool:
    """Return True if note satisfies all active metadata filters (AND across dimensions)."""
    for field, values in filters.items():
        if not values:
            continue
        note_val = getattr(note, field, None)
        if note_val not in values:
            return False
    return True


def _select_vault_notes(
    vault_root: Path,
    *,
    query: str,
    limit: int,
    cursor: str | None = None,
    filters: dict[str, list[str]] | None = None,
) -> tuple[list[VaultBrowserNoteState], int, int, bool, str | None, int]:
    needle = query.strip().casefold()
    cursor_path = str(cursor or "").strip() or None
    active_filters = filters or {}
    total_notes = 0
    filtered_notes = 0
    unreadable_notes = 0
    page_window_limit = limit + 1
    # Keep only the lexicographically-smallest page window without
    # materializing the full sorted collection in memory.
    selected_heap: list[tuple[str, VaultBrowserNoteState]] = []
    previous_cursor_heap: list[str] = []

    def record_file_error(safe_path: str) -> None:
        nonlocal total_notes, unreadable_notes
        if not _is_hidden_browser_path(safe_path):
            total_notes += 1
            unreadable_notes += 1

    for candidate, safe_path in _iter_vault_note_files(vault_root, on_file_error=record_file_error):
        if _is_hidden_browser_path(safe_path):
            continue
        try:
            if not stat.S_ISREG(candidate.stat().st_mode):
                continue
            body = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            # Count the failed Markdown candidate without exposing its path,
            # body, or exception. Filtering/pagination only use readable notes;
            # the response explicitly marks their projection as incomplete.
            record_file_error(safe_path)
            continue
        total_notes += 1
        title = _browser_title(body, fallback=candidate.stem)
        _, parsed_body = _split_frontmatter(body)
        if (
            needle
            and needle not in safe_path.casefold()
            and needle not in title.casefold()
            and needle not in parsed_body.casefold()
        ):
            continue
        path_zone = _zone_for_path(safe_path)
        metadata = _parse_note_artifact_metadata(body, path_derived_zone=path_zone)
        note = VaultBrowserNoteState(
            note_path=safe_path,
            title=title,
            zone=metadata["zone"],
            zone_source=metadata["zone_source"],
            zone_authority_role=metadata["zone_authority_role"],
            zone_provenance=metadata["zone_provenance"],
            zone_degradation=metadata["zone_degradation"],
            uuid=metadata["uuid"],
            kind=metadata["kind"],
            review_state=metadata["review_state"],
            trust=metadata["trust"],
            origin=metadata["origin"],
            source_ref=metadata["source_ref"],
            created=metadata["created"],
            updated=metadata["updated"],
            frontmatter_valid=metadata["frontmatter_valid"],
            missing_required_fields=metadata["missing_required_fields"],
        )
        if not _note_matches_filters(note, active_filters):
            continue
        filtered_notes += 1
        if cursor_path is not None and note.note_path <= cursor_path:
            heapq.heappush(previous_cursor_heap, note.note_path)
            if len(previous_cursor_heap) > limit + 1:
                heapq.heappop(previous_cursor_heap)
            continue
        key = note.note_path
        if len(selected_heap) < page_window_limit:
            heapq.heappush(selected_heap, (_invert_lex(key), note))
        elif _invert_lex(key) > selected_heap[0][0]:
            heapq.heapreplace(selected_heap, (_invert_lex(key), note))

    selected = sorted((item[1] for item in selected_heap), key=lambda note: note.note_path)
    previous_window = sorted(previous_cursor_heap)
    previous_cursor = previous_window[0] if len(previous_window) > limit else None
    return (
        selected[:limit], total_notes, filtered_notes, len(selected) > limit,
        previous_cursor, unreadable_notes,
    )


def _vault_browser_pagination(
    *,
    notes: list[VaultBrowserNoteState],
    cursor: str | None,
    limit: int,
    filtered_notes: int,
    has_next: bool,
    previous_cursor: str | None,
) -> VaultBrowserPaginationState:
    return VaultBrowserPaginationState(
        cursor=str(cursor).strip() if cursor else None,
        next_cursor=notes[-1].note_path if has_next else None,
        previous_cursor=previous_cursor,
        page_size=limit,
        returned_notes=len(notes),
        total_filtered_notes=filtered_notes,
        has_next=has_next,
        has_previous=bool(cursor),
    )


def _attach_receipts_to_notes(
    notes: list[VaultBrowserNoteState],
    *,
    vault_root: Path,
) -> list[VaultBrowserNoteState]:
    scoped = _SCOPED_COMPANION_READ.get()
    if scoped is not None and scoped.vault_binding_id is None:
        # A zero-binding selection owns no receipts.
        return notes
    # A scoped read returns only receipts stamped with the request binding at
    # emission, so a UUID or note path shared across bindings never surfaces
    # another binding's receipt (MVR-05B4c2).
    projection = receipts_for_artifacts(
        [
            ArtifactReceiptTarget(
                artifact_uuid=note.uuid,
                note_path=note.note_path,
            )
            for note in notes
        ],
        vault_root=vault_root,
        binding=scoped.vault_binding_id if scoped is not None else None,
    )
    if projection is None:
        return notes
    return [
        note.model_copy(
            update={
                "receipts": [
                    VaultReceiptState.model_validate(receipt)
                    for receipt in projection.get(note.note_path, [])
                ]
            }
        )
        for note in notes
    ]


def _attach_agent_memory_posture_to_notes(
    notes: list[VaultBrowserNoteState],
    *,
    vault_root: Path,
) -> list[VaultBrowserNoteState]:
    scoped = _SCOPED_COMPANION_READ.get()
    # A scoped read matches only candidates stamped with the request binding, so a
    # UUID or note path shared across bindings never surfaces another binding's
    # candidate (MVR-05B4c1).
    queue = (
        _scoped_memory_review_queue(scoped)
        if scoped is not None
        else _orientation_memory_review_queue()
    )
    projection = agent_memory_posture_for_artifacts(
        [
            AgentMemoryPostureTarget(
                artifact_uuid=note.uuid,
                note_path=note.note_path,
            )
            for note in notes
        ],
        queue=queue,
        vault_root=vault_root,
    )
    if projection is None:
        return notes
    return [
        note.model_copy(
            update={
                "agent_memory_posture": VaultAgentMemoryPostureState.model_validate(
                    projection[note.note_path]
                )
            }
        )
        for note in notes
    ]


def _invert_lex(value: str) -> str:
    return "".join(chr(0x10FFFF - ord(ch)) for ch in value)


def _filter_notes(
    notes: list[VaultBrowserNoteState],
    *,
    query: str,
) -> list[VaultBrowserNoteState]:
    if not query:
        return notes
    needle = query.strip().lower()
    if not needle:
        return notes
    return [
        note
        for note in notes
        if needle in note.note_path.lower() or needle in note.title.lower()
    ]


def _browser_title(body: str, *, fallback: str) -> str:
    if body.startswith("---\n"):
        lines = body.splitlines()
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() == "title":
                parsed = value.strip().strip('"').strip("'")
                if parsed:
                    return parsed
    return _extract_title(body, fallback=fallback)


_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _normalize_relation_token(value: str) -> str:
    token = str(value or "").strip()
    if "|" in token:
        token = token.split("|", 1)[0]
    if "#" in token:
        token = token.split("#", 1)[0]
    token = token.strip()
    if token.endswith(".md"):
        token = token[:-3]
    return token.lower()


def _wikilink_targets(body: str) -> set[str]:
    targets: set[str] = set()
    for match in _WIKILINK_RE.finditer(body):
        token = _normalize_relation_token(match.group(1))
        if token:
            targets.add(token)
    return targets


def _coerce_relation_tags(raw: object) -> set[str]:
    if raw is None:
        return set()
    values: list[object]
    if isinstance(raw, list):
        values = raw
    elif isinstance(raw, tuple | set):
        values = list(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            values = [part.strip().strip('"').strip("'") for part in stripped[1:-1].split(",")]
        elif "," in stripped:
            values = [part.strip() for part in stripped.split(",")]
        else:
            values = [stripped]
    else:
        values = [raw]
    return {
        str(value).strip().lstrip("#").lower()
        for value in values
        if str(value).strip()
    }


def _frontmatter_dict(body: str) -> dict:
    fm_inner, _ = _split_frontmatter(body)
    if fm_inner is None:
        return {}
    try:
        raw = yaml.safe_load(fm_inner) or {}
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _collect_relation_notes(vault_root: Path) -> list[dict[str, object]]:
    notes: list[dict[str, object]] = []
    if not vault_root.exists():
        return notes
    for candidate, safe_path in _iter_vault_note_files(vault_root):
        if not candidate.is_file():
            continue
        if _is_hidden_browser_path(safe_path):
            continue
        try:
            body = candidate.read_text(encoding="utf-8")
        except Exception:
            continue
        path_zone = _zone_for_path(safe_path)
        metadata = _parse_note_artifact_metadata(body, path_derived_zone=path_zone)
        # Companions retain the source UUID for continuity; they do not own
        # that human identity. Keep their path rows for read-only inspection,
        # including aliases, without admitting them as UUID-scoped targets.
        owns_identity = not is_companion_path(candidate, vault_root)
        artifact_uuid = metadata["uuid"] if owns_identity else None
        source_note_path = _vault_relative(candidate.resolve(), vault_root.resolve())
        if source_note_path is None:
            continue
        frontmatter = _frontmatter_dict(body)
        tags = _coerce_relation_tags(frontmatter.get("tags") or frontmatter.get("tag"))
        title = _browser_title(body, fallback=candidate.stem)
        notes.append(
            {
                "note_path": safe_path,
                "title": title,
                "artifact_uuid": artifact_uuid,
                "owns_identity": owns_identity,
                "source_note_path": source_note_path,
                "kind": metadata["kind"],
                "zone": metadata["zone"],
                "source_ref": metadata["source_ref"],
                "tags": tags,
                "wikilink_targets": _wikilink_targets(body),
            }
        )
    return notes


def _relation_link_keys(note: dict[str, object]) -> set[str]:
    note_path = str(note.get("note_path") or "")
    title = str(note.get("title") or "")
    uuid = str(note.get("artifact_uuid") or "")
    path = PurePosixPath(note_path)
    candidates = {
        note_path,
        note_path.removesuffix(".md"),
        path.name,
        path.name.removesuffix(".md"),
        title,
        uuid,
    }
    return {
        _normalize_relation_token(value)
        for value in candidates
        if str(value).strip()
    }


def _resolve_human_uuid_scope(
    notes: list[dict[str, object]], *, artifact_uuid: str
) -> dict[str, object]:
    matches = [note for note in notes if note.get("artifact_uuid") == artifact_uuid]
    if not matches:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "artifact_not_found",
                "message": "No human vault note exists for the requested artifact_uuid.",
                "artifact_uuid": artifact_uuid,
            },
        )
    source_paths = {
        str(note.get("source_note_path") or note.get("note_path")) for note in matches
    }
    if len(source_paths) > 1:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "artifact_uuid_conflict",
                "message": "Multiple human vault notes share the requested artifact_uuid.",
                "artifact_uuid": artifact_uuid,
            },
        )
    # A human symlink is another locator for the same source, not a second
    # human artifact. Prefer the genuine source's row when it is enumerated.
    return next(
        (note for note in matches if note.get("note_path") == note.get("source_note_path")),
        matches[0],
    )


def _resolve_related_scope(
    notes: list[dict[str, object]],
    *,
    note_path: str | None,
    artifact_uuid: str | None,
) -> dict[str, object]:
    target: dict[str, object] | None = None
    if note_path:
        target = next((note for note in notes if note.get("note_path") == note_path), None)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "artifact_not_found",
                    "message": "No vault note exists for the requested note_path.",
                    "note_path": note_path,
                },
            )
    if artifact_uuid:
        uuid_match = _resolve_human_uuid_scope(notes, artifact_uuid=artifact_uuid)
        if target is not None and (
            target.get("owns_identity") is False
            or target.get("source_note_path", target.get("note_path"))
            != uuid_match.get("source_note_path", uuid_match.get("note_path"))
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "artifact_scope_mismatch",
                    "message": "note_path and artifact_uuid identify different artifacts.",
                    "note_path": note_path,
                    "artifact_uuid": artifact_uuid,
                },
            )
        target = uuid_match
    if target is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "artifact_scope_required",
                "message": "Provide note_path and/or artifact_uuid for artifact-scoped Find.",
            },
        )
    return target


def _resolve_vault_action_scope(
    notes: list[dict[str, object]],
    *,
    note_path: str | None,
    artifact_uuid: str | None,
    action_name: str,
) -> dict[str, object]:
    target: dict[str, object] | None = None
    if note_path:
        target = next((note for note in notes if note.get("note_path") == note_path), None)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "artifact_not_found",
                    "message": f"No vault note exists for the requested {action_name} note_path.",
                    "note_path": note_path,
                },
            )
    if artifact_uuid:
        uuid_match = _resolve_human_uuid_scope(notes, artifact_uuid=artifact_uuid)
        if target is not None and (
            target.get("owns_identity") is False
            or target.get("source_note_path", target.get("note_path"))
            != uuid_match.get("source_note_path", uuid_match.get("note_path"))
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "artifact_scope_mismatch",
                    "message": "note_path and artifact_uuid identify different artifacts.",
                    "note_path": note_path,
                    "artifact_uuid": artifact_uuid,
                },
            )
        target = uuid_match
    if target is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "artifact_scope_required",
                "message": f"Provide note_path and/or artifact_uuid for {action_name}.",
            },
        )
    if target.get("owns_identity") is False:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "artifact_scope_read_only",
                "message": "Companion notes support read-only path inspection.",
                "note_path": note_path,
            },
        )
    return target


def _stage_queue_review_panel_proposal(target: dict[str, object]) -> str:
    note_path = str(target.get("note_path") or "").strip()
    artifact_uuid = _str_or_none(target.get("artifact_uuid"))
    artifact_id = artifact_uuid or note_path
    proposal_id = uuid4().hex
    payload = {
        "operation": "queue_review",
        "note_path": note_path,
        "artifact_uuid": artifact_uuid,
        "source": "vault_browser",
    }
    intent_event = PanelIntentEvent(
        source=PanelEventSource(component="vault_browser", trigger="queue_review"),
        trace_id=proposal_id,
        payload=PanelIntentPayload(
            note=NoteRef(
                uuid=artifact_id,
                path=note_path,
                origin="vault_browser/queue_review",
            ),
            panel=PanelInfo(
                panel_id=proposal_id,
                instruction="vault browser governance: queue_review",
            ),
            actions=[
                PanelIntentAction(
                    id=proposal_id,
                    label="Queue for review",
                    checked=True,
                    mapping=PanelActionMapping(
                        id="queue_review",
                        intent_type="note_lifecycle",
                        downstream_event="panel.governance.requested",
                        trust_verb="APPLY",
                        params=payload,
                    ),
                )
            ],
        ),
    )
    confirm_module._proposal_store.stage(
        proposal_id,
        StagedProposal(
            artifact_id=artifact_id,
            intent_event=intent_event,
            trace_id=proposal_id,
        ),
    )
    return proposal_id


def _signal(signal: str, value: str, *, weight: int, provenance: str) -> dict[str, object]:
    return {
        "signal": signal,
        "value": value,
        "weight": weight,
        "provenance": provenance,
    }


def _related_signals(
    target: dict[str, object],
    candidate: dict[str, object],
) -> list[dict[str, object]]:
    target_path = str(target.get("note_path") or "")
    candidate_path = str(candidate.get("note_path") or "")
    target_keys = _relation_link_keys(target)
    candidate_keys = _relation_link_keys(candidate)
    target_links = target.get("wikilink_targets") or set()
    candidate_links = candidate.get("wikilink_targets") or set()
    target_tags = target.get("tags") or set()
    candidate_tags = candidate.get("tags") or set()
    signals: list[dict[str, object]] = []

    if isinstance(target_links, set) and target_links.intersection(candidate_keys):
        signals.append(
            _signal(
                "wikilink_outlink",
                candidate_path,
                weight=100,
                provenance=f"{target_path} wikilinks to candidate",
            )
        )
    if isinstance(candidate_links, set) and candidate_links.intersection(target_keys):
        signals.append(
            _signal(
                "wikilink_backlink",
                target_path,
                weight=100,
                provenance=f"{candidate_path} wikilinks to scope artifact",
            )
        )
    if isinstance(target_tags, set) and isinstance(candidate_tags, set):
        for tag in sorted(target_tags.intersection(candidate_tags)):
            signals.append(
                _signal(
                    "shared_tag",
                    tag,
                    weight=30,
                    provenance="frontmatter.tags",
                )
            )
    target_source = str(target.get("source_ref") or "")
    candidate_source = str(candidate.get("source_ref") or "")
    target_uuid = str(target.get("artifact_uuid") or "")
    candidate_uuid = str(candidate.get("artifact_uuid") or "")
    if candidate_source and candidate_source in {target_path, target_uuid}:
        signals.append(
            _signal(
                "source_ref_points_to_scope",
                candidate_source,
                weight=80,
                provenance=f"{candidate_path} frontmatter.source_ref",
            )
        )
    if target_source and target_source in {candidate_path, candidate_uuid}:
        signals.append(
            _signal(
                "scope_source_ref_points_to_candidate",
                target_source,
                weight=80,
                provenance=f"{target_path} frontmatter.source_ref",
            )
        )
    if target_source and candidate_source and target_source == candidate_source:
        signals.append(
            _signal(
                "shared_source_ref",
                target_source,
                weight=60,
                provenance="frontmatter.source_ref",
            )
        )
    target_zone = str(target.get("zone") or "")
    candidate_zone = str(candidate.get("zone") or "")
    if target_zone and candidate_zone and target_zone == candidate_zone:
        signals.append(
            _signal(
                "shared_zone",
                target_zone,
                weight=10,
                provenance="frontmatter.zone/path zone",
            )
        )
    return signals


def _rank_related_notes(
    target: dict[str, object],
    notes: list[dict[str, object]],
    *,
    limit: int,
) -> list[VaultRelatedResultState]:
    results: list[VaultRelatedResultState] = []
    target_path = target.get("note_path")
    for candidate in notes:
        if candidate.get("note_path") == target_path:
            continue
        signals = _related_signals(target, candidate)
        if not signals:
            continue
        ranking_score = sum(int(signal["weight"]) for signal in signals)
        results.append(
            VaultRelatedResultState(
                note_path=str(candidate.get("note_path") or ""),
                title=str(candidate.get("title") or ""),
                artifact_uuid=_str_or_none(candidate.get("artifact_uuid")),
                kind=_str_or_none(candidate.get("kind")),
                zone=_str_or_none(candidate.get("zone")),
                ranking_score=ranking_score,
                ranking_signals=[
                    VaultRelatedSignalState.model_validate(signal)
                    for signal in signals
                ],
            )
        )
    results.sort(key=lambda result: (-result.ranking_score, result.note_path))
    return results[:limit]


def _compose_note_with_preserved_frontmatter(*, original_content: str, new_body: str) -> str:
    if _body_contains_frontmatter(new_body):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "frontmatter_update_not_allowed",
                "state": "failure",
                "message": (
                    "active-note body update only accepts body content; "
                    "frontmatter changes require a governed flow"
                ),
            },
        )
    frontmatter_inner, _ = _split_frontmatter(original_content)
    if frontmatter_inner is not None:
        return f"---{frontmatter_inner}\n---\n{new_body}"
    return new_body if new_body.endswith("\n") else f"{new_body}\n"


def _write_rewritten_note_or_409(
    note_path: Path,
    content: str,
    *,
    vault_root: Path,
    expected_version: str,
) -> None:
    try:
        write_note_from_absolute(
            note_path,
            content,
            vault_root=vault_root,
            expected_version=expected_version,
        )
    except KnowledgeWriteConflict as exc:
        receipt = exc.receipt
        if receipt is not None and receipt.outcome == "conflict_staged":
            detail: dict[str, str] = {
                "error": "write_conflict_staged",
                "state": "conflict_staged",
                "message": (
                    "The note changed before this edit committed; "
                    "the proposal was preserved separately."
                ),
            }
            if receipt.conflict_artifact is not None:
                detail["conflict_artifact"] = receipt.conflict_artifact
        else:
            detail = {
                "error": "write_conflict",
                "state": "failure",
                "message": str(exc),
            }
        raise HTTPException(status_code=409, detail=detail) from exc


@router.get(
    "/vault-browser",
    response_model=VaultBrowserStateResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def read_companion_vault_browser(
    q: str = Query("", description="Case-insensitive literal filter by path, title, or parsed body"),
    limit: int = Query(250, ge=1, le=1000),
    cursor: str | None = Query(None, description="Cursor note_path from the prior page"),
    kind: list[str] = Query(default=[], description="Filter by artifact kind (multi-value)"),
    zone: list[str] = Query(default=[], description="Filter by zone (multi-value)"),
    review_state: list[str] = Query(default=[], description="Filter by review_state (multi-value)"),
    trust: list[str] = Query(default=[], description="Filter by trust tier (multi-value)"),
) -> VaultBrowserStateResponse:
    # Vault Browser MLP v0 surface. Contract:
    # docs/VAULT_BROWSER_CAPABILITY_CONTRACT.md §6. Read-only Markdown
    # enumeration with deterministic title/path filtering, active-vault
    # identity, and explicit empty / error / identity-unavailable states.
    # ``q`` matches path/title and parsed Markdown body text; frontmatter is
    # excluded from the body surface so arbitrary metadata is not searchable.
    # Hidden / dot-prefixed folders are excluded.
    # Metadata filters (kind, zone, review_state, trust) added in #1254.
    vault_root = _active_companion_vault_root_or_picker()
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    effective_limit = min(limit, _safe_vault_browse_max_notes())
    active_filters: dict[str, list[str]] = {}
    if kind:
        active_filters["kind"] = list(kind)
    if zone:
        active_filters["zone"] = list(zone)
    if review_state:
        active_filters["review_state"] = list(review_state)
    if trust:
        active_filters["trust"] = list(trust)
    selected, total_notes, filtered_notes, has_next_page, previous_cursor, unreadable_notes = _select_vault_notes(
        vault_root,
        query=q,
        limit=effective_limit,
        cursor=cursor,
        filters=active_filters,
    )
    pagination = _vault_browser_pagination(
        notes=selected,
        cursor=cursor,
        limit=effective_limit,
        filtered_notes=filtered_notes,
        has_next=has_next_page,
        previous_cursor=previous_cursor,
    )
    selected = _attach_receipts_to_notes(selected, vault_root=vault_root)
    selected = _attach_agent_memory_posture_to_notes(selected, vault_root=vault_root)
    identity = _vault_identity_state(vault_root)
    identity_available = (
        bool(identity.vault_name.strip()) and identity.channel in {"dev", "test", "prod"}
    )
    # Surface nested vault roots as selectable boundaries (drill-in), never as
    # merged notes (#2313). Skip any under hidden/dot folders for parity with
    # the note enumeration's hidden-path exclusion.
    nested_roots = [
        VaultNestedRootState(
            note_path=child_path,
            name=PurePosixPath(child_path).name,
        )
        for child_path in _iter_nested_vault_roots(vault_root)
        if not _is_hidden_browser_path(child_path + "/_")
    ]
    nested_roots.sort(key=lambda root: root.note_path)
    return VaultBrowserStateResponse(
        notes=selected,
        query=q,
        total_notes=total_notes,
        filtered_notes=filtered_notes,
        read_only=True,
        state="partial" if unreadable_notes else "ready",
        degraded_reason="note_read_failed" if unreadable_notes else None,
        unreadable_notes=unreadable_notes,
        vault_identity=identity,
        identity_available=identity_available,
        active_filters=active_filters,
        pagination=pagination,
        nested_vault_roots=nested_roots,
    )


def _safe_vault_link_index_max() -> int:
    raw = os.getenv("VAULT_LINK_INDEX_MAX")
    if raw is None:
        return 5000
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 5000


def _collect_vault_note_paths(vault_root: Path, *, limit: int) -> tuple[list[str], bool]:
    """Enumerate every non-hidden Markdown note path under the vault (read-only).

    Returns (sorted_paths, truncated). No file content is read and nothing is
    written; only paths are collected for link resolution (#1431).
    """
    paths: list[str] = []
    truncated = False
    for candidate, safe_path in _iter_vault_note_files(vault_root):
        if not candidate.is_file():
            continue
        if _is_hidden_browser_path(safe_path):
            continue
        paths.append(safe_path)
        if len(paths) >= limit:
            truncated = True
            break
    paths.sort()
    return paths, truncated


@router.get(
    "/vault-link-index",
    response_model=VaultLinkIndexResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def read_companion_vault_link_index() -> VaultLinkIndexResponse | VaultSelectionRequiredResponse:
    # #1431 — complete read-only note-path listing so the Companion UI can seed
    # VaultLinkResolver and resolve vault-internal wikilinks end-to-end. Mirrors
    # the vault browser's read-only posture (no mutation, no write path); the UI
    # must not read the filesystem directly (UI_RUNTIME_BOUNDARIES).
    vault_root = _active_companion_vault_root_or_picker()
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    note_paths, truncated = _collect_vault_note_paths(
        vault_root, limit=_safe_vault_link_index_max()
    )
    identity = _vault_identity_state(vault_root)
    identity_available = (
        bool(identity.vault_name.strip()) and identity.channel in {"dev", "test", "prod"}
    )
    return VaultLinkIndexResponse(
        note_paths=note_paths,
        total_notes=len(note_paths),
        truncated=truncated,
        read_only=True,
        vault_identity=identity,
        identity_available=identity_available,
    )


@router.get(
    "/vault-related",
    response_model=VaultRelatedResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def read_companion_vault_related(
    note_path: str | None = Query(
        default=None,
        description="Vault-relative markdown note path to use as the Find scope.",
    ),
    artifact_uuid: str | None = Query(
        default=None,
        description="Artifact UUID to use as the Find scope.",
    ),
    limit: int = Query(10, ge=1, le=50),
) -> VaultRelatedResponse | VaultSelectionRequiredResponse:
    """Return deterministic, read-only related artifacts for one vault artifact.

    This intentionally does not reuse ``/search`` because that route is text /
    embedding search. Vault Browser ``find_related`` requires artifact scope and
    surfaced ranking/provenance signals so Browse and Find remain separate.
    """
    if note_path is None and artifact_uuid is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "artifact_scope_required",
                "message": "Provide note_path and/or artifact_uuid for artifact-scoped Find.",
            },
        )
    safe_note_path = (
        _validate_workspace_markdown_note_path(note_path)
        if note_path is not None
        else None
    )
    safe_artifact_uuid = artifact_uuid.strip() if artifact_uuid else None
    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_note_path,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    notes = _collect_relation_notes(vault_root)
    target = _resolve_related_scope(
        notes,
        note_path=safe_note_path,
        artifact_uuid=safe_artifact_uuid,
    )
    identity = _vault_identity_state(vault_root)
    identity_available = (
        bool(identity.vault_name.strip()) and identity.channel in {"dev", "test", "prod"}
    )
    target_note_path = str(target.get("note_path") or "")
    target_uuid = _str_or_none(target.get("artifact_uuid"))
    return VaultRelatedResponse(
        scope=VaultRelatedScopeState(
            note_path=target_note_path,
            artifact_uuid=target_uuid,
        ),
        results=_rank_related_notes(target, notes, limit=limit),
        read_only=True,
        data_mode="read_only",
        vault_identity=identity,
        identity_available=identity_available,
    )


@router.post(
    "/vault-browser/actions/queue-review",
    response_model=VaultBrowserQueueReviewResponse | VaultSelectionRequiredResponse,
)
def queue_vault_browser_review(
    req: VaultBrowserQueueReviewRequest,
) -> VaultBrowserQueueReviewResponse | VaultSelectionRequiredResponse:
    safe_note_path = (
        _validate_workspace_markdown_note_path(req.note_path)
        if req.note_path is not None
        else None
    )
    safe_artifact_uuid = req.artifact_uuid.strip() if req.artifact_uuid else None
    vault_root = _active_companion_vault_root_or_picker(requested_note_path=safe_note_path)
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    target = _resolve_vault_action_scope(
        _collect_relation_notes(vault_root),
        note_path=safe_note_path,
        artifact_uuid=safe_artifact_uuid,
        action_name="queue_review",
    )
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed("companion.vault_browser.queue_review")
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "writeguard_blocked",
                "state": "blocked",
                "message": str(exc),
                "reason": exc.reason,
            },
        ) from exc

    proposal_id = _stage_queue_review_panel_proposal(target)
    note_path = str(target.get("note_path") or "")
    artifact_uuid = _str_or_none(target.get("artifact_uuid"))
    artifact_id = artifact_uuid or note_path
    return VaultBrowserQueueReviewResponse(
        intent_id=proposal_id,
        proposal_id=proposal_id,
        artifact_id=artifact_id,
        artifact_uuid=artifact_uuid,
        note_path=note_path,
    )


@router.post("/briefing/first-contact")
def trigger_first_contact_briefing() -> dict[str, object]:
    """Run the derived day-start fallback without widening orientation reads."""

    from app.briefing.trigger import first_contact_briefing

    context = _companion_read_vault_context()
    if context.status != "selected" or not context.active_vault_path:
        return {
            "triggered": False,
            "reason": "vault_not_selected",
            "briefing": read_today_briefing(),
        }
    result = first_contact_briefing(vault_context=context)
    return {
        "triggered": result.triggered,
        "reason": result.reason,
        "date": result.briefing_date.isoformat(),
        "briefing": read_today_briefing(),
    }


@router.get("/briefing/today")
@_scoped_companion_read
def read_today_briefing() -> dict[str, object]:
    """Return the read-only day-start projection and honest listen availability."""

    from app.briefing.config import BRIEFING_TIMEZONE
    from app.briefing.surface import collect_day_start_briefing

    today = datetime.datetime.now(ZoneInfo(BRIEFING_TIMEZONE)).date()
    context = _companion_read_vault_context()
    if context.status != "selected" or not context.active_vault_path:
        projection: dict[str, object] = {
            "state": "pending",
            "date": today.isoformat(),
            "preview": "",
            "degraded_sections": [],
            "sections": [],
            "read_only": True,
            "reason": "vault_not_selected",
        }
    else:
        projection = dict(
            collect_day_start_briefing(vault_context=context, for_date=today)
        )

    try:
        config = load_tts_config()
        status = tts_runtime_status(config)
        providers = status.get("providers", {})
        provider_available = any(
            bool(provider.get("available"))
            for provider in providers.values()
            if isinstance(provider, dict)
        )
        tts_available = bool(config.enabled and provider_available)
    except Exception:
        # Audio is additive. A status-probe failure must leave the text card usable.
        tts_available = False
    projection["tts_available"] = tts_available
    projection["tts_unavailable_reason"] = (
        None
        if projection["tts_available"]
        else "Local TTS provider/model unavailable."
    )
    return projection


@router.get(
    "/orientation",
    response_model=WorkspaceOrientationResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_document_read
def read_companion_orientation() -> WorkspaceOrientationResponse | VaultSelectionRequiredResponse:
    trace_id = uuid4().hex
    generated_at = datetime.datetime.now(datetime.timezone.utc)
    stale_after = generated_at + datetime.timedelta(seconds=ORIENTATION_STALE_AFTER_SECONDS)

    try:
        # The orientation/entry projection applies the ``status == "selected"``
        # selection gate (``require_initialized=True``), the same gate the write
        # boundary uses. A configured ``VAULT_ROOT`` is never silently resolved as
        # the active vault when nothing is *selected*: a ``none`` context yields
        # the ``no_vault_bound`` picker and a selected-but-``uninitialized`` bare
        # directory (``active_vault_id is null``) yields the ``uninitialized``
        # picker — never a ``VAULT_ROOT``-derived orientation that the page maps to
        # ``cold_start`` (the #2309 Option-2 split-brain on the entry path, #2653).
        #
        # This is narrower than read tolerance on the *content* surfaces: a
        # selected-but-``uninitialized`` directory stays readable for the note read
        # and vault-browser enumeration (#2312). Only the entry projection requires
        # ``selected``, because ``SYSTEM_ENTRY_POINT_SPEC.md`` gates the
        # ``cold_start`` state on a *bound/selected* vault — an unselected vault is
        # the ``no_vault`` picker, not ``cold_start``.
        vault_root = _active_companion_vault_root_or_picker(
            trace_id=trace_id,
            require_initialized=True,
        )
        if isinstance(vault_root, VaultSelectionRequiredResponse):
            return vault_root
        identity = _orientation_identity(vault_root)
        scoped = _SCOPED_COMPANION_READ.get()
        # A scoped read sees only its binding's runtime signals (MVR-05B4c4).
        orientation_signals = _request_orientation_signals()
    except HTTPException:
        raise
    except Exception as exc:
        raise _orientation_error(
            trace_id,
            "The workspace orientation source could not be reached",
        ) from exc

    degraded_reasons: list[str] = []
    leave_point: WorkspaceOrientationLeavePoint | None = None
    open_loops: list[WorkspaceOrientationOpenLoop] = []
    notable_changes: list[WorkspaceOrientationNotableChange] = []
    resurface_candidates: list[WorkspaceOrientationResurfaceCandidate] = []
    mutation_intents: list[WorkspaceOrientationMutationIntent] = []

    try:
        if orientation_signals is None:
            raise RuntimeError("no binding to scope the orientation source to")
        frame = build_orientation_frame(signals=orientation_signals)
        leave_point = _orientation_leave_point(
            orientation_signals,
            frame_label=frame.explanation.leave_point,
            identity=identity,
            vault_root=vault_root,
            vault_binding_id=scoped.vault_binding_id if scoped is not None else None,
        )
        open_loops = _orientation_open_loops(frame.explanation.open_items)
        notable_changes = _orientation_notable_changes(
            orientation_signals,
            label=frame.explanation.notable_change,
        )
    except Exception:
        degraded_reasons.append("orientation_source_unavailable")

    try:
        if orientation_signals is None:
            raise RuntimeError("no binding to scope the resurfacing source to")
        resurface_candidates = _orientation_resurface_candidates(orientation_signals)
    except Exception:
        degraded_reasons.append("resurfacing_source_unavailable")

    try:
        memory = _orientation_memory_summary()
    except Exception:
        degraded_reasons.append("memory_source_unavailable")
        memory = WorkspaceOrientationMemory(
            pending_candidate_count=0,
            source_ref=_orientation_source_ref(
                "derived",
                "unavailable",
                "memory source unavailable",
            ),
        )

    try:
        mutation_intents = _orientation_memory_mutation_intents(
            resurface_candidates,
            trace_id=trace_id,
            emitted_at=generated_at,
        )
    except Exception:
        degraded_reasons.append("memory_intent_trace_unavailable")

    try:
        governance = _orientation_governance_summary()
    except Exception:
        degraded_reasons.append("governance_source_unavailable")
        governance = WorkspaceOrientationGovernance(
            pending_proposal_count=0,
            pending_receipt_count=0,
            latest_receipt_outcome=None,
            source_ref=_orientation_source_ref(
                "derived",
                "unavailable",
                "governance source unavailable",
            ),
        )

    recents_anchor = _orientation_recents_anchor(vault_root)

    degraded = bool(degraded_reasons)
    return WorkspaceOrientationResponse(
        scope=WorkspaceOrientationScope(
            vault_id=identity.vault_name,
            channel=identity.channel,
        ),
        meta=WorkspaceOrientationMeta(
            as_of=_orientation_iso(generated_at) or generated_at.isoformat(),
            trace_id=trace_id,
            freshness="partial" if degraded else "fresh",
            stale_after=_orientation_iso(stale_after) or stale_after.isoformat(),
            degraded_reasons=degraded_reasons,
        ),
        leave_point=leave_point,
        open_loops=open_loops,
        notable_changes=notable_changes,
        resurface=WorkspaceOrientationResurface(candidates=resurface_candidates),
        memory=memory,
        governance=governance,
        guards=WorkspaceOrientationGuards(
            runtime_posture="degraded" if degraded else "healthy",
            degraded=degraded,
            reasons=degraded_reasons,
            source_ref=_orientation_source_ref(
                "status",
                "api-status-derived",
                "minimal status posture",
            ),
        ),
        mutation_intents=mutation_intents,
        recents_anchor=recents_anchor,
    )


@router.post("/tts/plan", response_model=CompanionTTSPlanResponse)
def plan_companion_tts(req: CompanionTTSRequest) -> CompanionTTSPlanResponse:
    config = load_tts_config()
    try:
        plan = build_tts_plan(
            text=req.text,
            config=config,
            language=req.language,
            rate=req.rate,
        )
    except TTSNormalizedTextEmptyError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "tts_text_empty_after_normalization", "message": str(exc)},
        ) from exc
    except TTSUnsafeCacheRootError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "tts_unsafe_cache_root", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=413,
            detail={"error": "tts_request_too_large", "message": str(exc)},
        ) from exc
    return CompanionTTSPlanResponse.model_validate(plan)


@router.post("/tts/synthesize", response_model=CompanionTTSSynthesizeResponse)
def synthesize_companion_tts(req: CompanionTTSRequest) -> CompanionTTSSynthesizeResponse:
    config = load_tts_config()
    try:
        result = synthesize_tts(
            text=req.text,
            config=config,
            language=req.language,
            rate=req.rate,
        )
    except TTSNormalizedTextEmptyError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "tts_text_empty_after_normalization", "message": str(exc)},
        ) from exc
    except TTSUnsafeCacheRootError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "tts_unsafe_cache_root", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=413,
            detail={"error": "tts_request_too_large", "message": str(exc)},
        ) from exc
    status_code = 200 if result["ok"] or result["state"] == "cached" else 503
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=result)
    return CompanionTTSSynthesizeResponse.model_validate(result)


@router.get("/tts/status", response_model=CompanionTTSStatusResponse)
def read_companion_tts_status() -> CompanionTTSStatusResponse:
    config = load_tts_config()
    return CompanionTTSStatusResponse.model_validate(tts_runtime_status(config))


@router.get("/tts/audio/{cache_key}.wav")
def read_companion_tts_audio(cache_key: str) -> FileResponse:
    if re.fullmatch(r"[a-f0-9]{64}", cache_key) is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "audio_not_found", "message": "No cached audio exists for the requested key."},
        )
    config = load_tts_config()
    path = audio_path(config, cache_key)
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail={"error": "audio_not_found", "message": "No cached audio exists for the requested key."},
        )
    return FileResponse(path, media_type="audio/wav")


@router.get(
    "/workspace",
    response_model=WorkspaceStateResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_document_read
def read_companion_workspace(
    note_path: str = Query(..., description="Runtime-relative note path"),
) -> WorkspaceStateResponse | VaultSelectionRequiredResponse:
    trace_id = uuid4().hex
    safe_note_path = _validate_workspace_note_path(note_path)
    admitted_context: dict[str, VaultContext] = {}
    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_note_path,
        trace_id=trace_id,
        context_snapshot_out=admitted_context,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    # Reuse the exact snapshot that admitted this artifact root. A later
    # selection must not supply presentation IDs for an earlier artifact.
    workspace_context_snapshot = admitted_context.get("context")
    artifact_path = _find_workspace_note(vault_root, safe_note_path)
    if artifact_path is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "note_not_found",
                "message": "No note exists for the requested note_path",
                "note_path": safe_note_path,
                "trace_id": trace_id,
            },
        )

    body = artifact_path.read_text(encoding="utf-8")
    identity = resolve_note_artifact_identity(
        artifact_path=artifact_path,
        vault_root=vault_root,
        safe_note_path=safe_note_path,
        body=body,
        # Scoped and text-only reads report unresolved identity rather than
        # healing a missing UUID into the original source.
        heal_missing_uuid=(
            _SCOPED_COMPANION_READ.get() is None
            and runtime_activation_scope() == 'full'
        ),
        allow_recovered_identity=True,
    )
    if identity.identity_state == "healed":
        body = artifact_path.read_text(encoding="utf-8")
    canvas_enabled = _truthy_env("CANVAS_ENABLED")
    writeguard_status = _writeguard_status()
    workspace_update = _workspace_update_capability(
        canvas_enabled=canvas_enabled,
        writeguard_status=writeguard_status,
    )
    # A scoped read sees only its binding's runtime signals (MVR-05B4c4).
    orientation_signals = _request_orientation_signals()
    reflection_offer: ReflectionOfferState | None = None
    settings_path = vault_root / SETTINGS_DIR_NAME
    if settings_path.is_dir():
        reflection_context = VaultContext(
            status="selected",
            active_vault_path=str(vault_root),
            settings_path=str(settings_path),
        )
        try:
            offer = build_evening_reflection_offer(
                now=_reflection_now(),
                settings=load_reflection_settings(reflection_context),
            )
        except (OSError, ValueError):
            logger.warning("reflection offer settings unavailable", exc_info=True)
        else:
            if offer is not None:
                reflection_offer = ReflectionOfferState.model_validate(offer.as_payload())

    content_hash = _content_hash(body)
    calibration_revisit = _calibration_revisit_state(
        vault_root,
        vault_binding_id=_companion_vault_binding_id(),
    )
    selectable_options: list[PanelSelectableOption] = []
    # A recovered identity is read-only: it was never written to the create-once
    # note, so it must not offer checkbox mutation affordances (#5663).
    if identity.artifact_id and identity.identity_state != "recovered":
        selectable_options = extract_panel_selectable_options(
            body,
            artifact_id=identity.artifact_id,
            note_path=safe_note_path,
            content_hash=content_hash,
        )

    return WorkspaceStateResponse(
        artifact=ArtifactState(
            artifact_id=identity.artifact_id,
            artifact_kind=identity.artifact_kind,
            note_path=safe_note_path,
            title=_extract_title(body, fallback=artifact_path.stem),
            body=body,
            content_hash=content_hash,
            identity_source=identity.identity_source,
            identity_state=identity.identity_state,
            companion_of=identity.companion_of,
            owns_identity=identity.owns_identity,
        ),
        runtime=RuntimeState(
            environment_label=_safe_environment_label(),
            api_base_url_label=_safe_api_label(),
            trace_id=trace_id,
            vault_identity=_vault_identity_state(vault_root, context_snapshot=workspace_context_snapshot),
            ingest=_ingest_binding_state(vault_root),
            reorient=_reorient_state(signals=orientation_signals),
            resurface=_resurface_state(safe_note_path, signals=orientation_signals),
            commitments=_commitment_surface_state(vault_root),
        ),
        canvas=_canvas_state(safe_note_path, vault_root, canvas_enabled),
        panel=_panel_state(identity.artifact_id, selectable_options=selectable_options),
        suggestions=SuggestionsState(),
        guards=GuardState(
            canvas_enabled=canvas_enabled,
            writeguard_status=writeguard_status,
            update_flow_available=workspace_update.available,
            degraded=not canvas_enabled or writeguard_status == "unknown",
            workspace_update=workspace_update,
        ),
        reflection_offer=reflection_offer,
        calibration_revisit=calibration_revisit,
    )


@router.post(
    "/calibration/revisits/{decision_id}/decision",
    response_model=CalibrationRevisitActionResponse | VaultSelectionRequiredResponse,
)
def post_calibration_revisit_decision(
    decision_id: str,
    req: CalibrationRevisitDecisionRequest,
) -> CalibrationRevisitActionResponse | VaultSelectionRequiredResponse:
    """Record one visual-pick outcome through CAL-01's governed write path."""

    vault_root = _active_companion_vault_root_or_picker(require_initialized=True)
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    binding_id = _companion_vault_binding_id()
    # Assert before acquiring the shared lock so a blocked action performs no
    # path resolution or lock-file I/O at the route boundary.
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed(OUTCOME_RECEIPT_WRITE_ACTION)
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "writeguard_blocked",
                "state": "blocked",
                "message": str(exc),
            },
        ) from exc
    with revisit_action_lock(vault_root):
        resolved = _calibration_revisit_for_decision(
            decision_id,
            vault_root=vault_root,
            vault_binding_id=binding_id,
            rung_index=req.rung_index,
            decision_object_id=req.decision_object_id,
        )
        if isinstance(resolved, tuple):
            action, receipt = resolved
            if action != "answered":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "calibration_revisit_already_dismissed",
                        "message": "This revisit rung was already dismissed.",
                    },
                )
            return CalibrationRevisitActionResponse(
                status="answered",
                decision_id=decision_id,
                rung_index=int(receipt["rung_index"]),
                receipt=receipt,
            )
        pending = resolved
        try:
            receipt_kwargs: dict[str, Any] = {
                "decision_object_id": pending.decision_object_id,
                "decision_uuid": pending.decision_uuid,
                "rung_index": pending.rung_index,
                "outcome": req.outcome,
                "note": req.note.strip() if req.note and req.note.strip() else None,
                "vault_root": vault_root,
            }
            if binding_id != COMPATIBILITY_BINDING_ID:
                receipt_kwargs["vault_binding_id"] = binding_id
            receipt = append_outcome_receipt(**receipt_kwargs)
        except WritesBlockedError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "writeguard_blocked",
                    "state": "blocked",
                    "message": str(exc),
                },
            ) from exc
    return CalibrationRevisitActionResponse(
        status="answered",
        decision_id=str(pending.decision_uuid),
        rung_index=pending.rung_index,
        receipt=receipt,
    )


@router.post(
    "/calibration/revisits/{decision_id}/dismiss",
    response_model=CalibrationRevisitActionResponse | VaultSelectionRequiredResponse,
)
def post_calibration_revisit_dismiss(
    decision_id: str,
    req: CalibrationRevisitDismissRequest | None = None,
) -> CalibrationRevisitActionResponse | VaultSelectionRequiredResponse:
    """Defer one revisit through CAL-02's dismissal ledger only."""

    vault_root = _active_companion_vault_root_or_picker(require_initialized=True)
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    req = req or CalibrationRevisitDismissRequest()
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed(REVISIT_DISMISSAL_WRITE_ACTION)
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "writeguard_blocked",
                "state": "blocked",
                "message": str(exc),
            },
        ) from exc
    with revisit_action_lock(vault_root):
        resolved = _calibration_revisit_for_decision(
            decision_id,
            vault_root=vault_root,
            vault_binding_id=_companion_vault_binding_id(),
            rung_index=req.rung_index,
            decision_object_id=req.decision_object_id,
        )
        if isinstance(resolved, tuple):
            action, receipt = resolved
            if action != "dismissed":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "calibration_revisit_already_answered",
                        "message": "This revisit rung already has an outcome receipt.",
                    },
                )
            return CalibrationRevisitActionResponse(
                status="dismissed",
                decision_id=decision_id,
                rung_index=int(receipt["rung_index"]),
                receipt=None,
            )
        pending = resolved
        try:
            # This path never calls ``append_outcome_receipt`` or fabricates an outcome.
            append_revisit_dismissal(
                decision_object_id=pending.decision_object_id,
                decision_uuid=pending.decision_uuid,
                rung_index=pending.rung_index,
                vault_root=vault_root,
            )
        except WritesBlockedError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "writeguard_blocked",
                    "state": "blocked",
                    "message": str(exc),
                },
            ) from exc
    return CalibrationRevisitActionResponse(
        status="dismissed",
        decision_id=str(pending.decision_uuid),
        rung_index=pending.rung_index,
        # Dismissal is a CAL-02 ledger marker, never an outcome receipt.  Keep
        # the response field explicit so callers cannot mistake this action for
        # an answered calibration rung.
        receipt=None,
    )


@router.get(
    "/episode-debriefs",
    response_model=EpisodeDebriefListResponse | VaultSelectionRequiredResponse,
)
@_scoped_companion_read
def read_companion_episode_debriefs() -> EpisodeDebriefListResponse | VaultSelectionRequiredResponse:
    """Read-only projection of fresh debriefs from the durable debrief notes."""

    from app.episode_debrief.review import DebriefReviewError, list_fresh_debriefs

    vault_root = _active_companion_vault_root_or_picker()
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    try:
        fresh = list_fresh_debriefs(vault_root)
    except DebriefReviewError as exc:
        # Unknown, not empty: an unreadable debrief location is never "no debriefs".
        raise HTTPException(
            status_code=409, detail={"error": "episode_debriefs_unreadable", "message": str(exc)},
        ) from exc
    return EpisodeDebriefListResponse(fresh=fresh)


@router.get("/retention-candidates")
def read_companion_retention_candidates() -> dict[str, Any]:
    """Read-only list of retention candidates with rationale (#6718); declares no action."""

    from app.retention.candidates_view import (
        RetentionLedgerCorruptError,
        read_configured_retention_candidates_view,
    )

    try:
        view = read_configured_retention_candidates_view()
    except RetentionLedgerCorruptError as exc:
        # Unknown, not empty: a corrupt ledger is never "no candidates".
        raise HTTPException(
            status_code=409,
            detail={"error": "retention_ledger_unreadable", "message": str(exc)},
        ) from exc
    return jsonable_encoder(view)


@router.get("/meeting-sidecar/{meeting_id}")
def read_companion_meeting_sidecar(meeting_id: str) -> dict[str, Any]:
    """Private, read-only meeting sidecar cards on the Companion shell (#6708); no actions."""

    from app.meeting_context.sidecar_cards import read_sidecar_view

    return jsonable_encoder(read_sidecar_view(meeting_id, host="companion_shell"))


@router.post("/meeting-sidecar/{meeting_id}/questions")
def ask_companion_meeting_question(meeting_id: str, req: MeetingQuestionRequest) -> dict[str, Any]:
    """Ask a direct question from the Companion shell sidecar (#6763).

    Read-only: the S9 answer path writes nothing and its answer joins the private sidecar.
    """

    from app.meeting_context.direct_question import ask_meeting_question
    from app.meeting_context.sidecar_cards import read_sidecar_view

    answer = ask_meeting_question(meeting_id=meeting_id, question=req.question)
    return {
        "answer": jsonable_encoder(answer),
        "view": jsonable_encoder(read_sidecar_view(meeting_id, host="companion_shell")),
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


def _meeting_note_vault_root(*, write: bool) -> Path:
    """The Companion's own active vault for meeting-note review (never a process-global root)."""

    root = _active_companion_vault_root_or_picker(require_initialized=write)
    if isinstance(root, VaultSelectionRequiredResponse):
        raise HTTPException(
            status_code=409,
            detail={"error": "vault_not_selected", "message": "Select a vault to review the meeting note."},
        )
    return Path(root)


@router.get("/meeting-sidecar/{meeting_id}/note-draft")
def read_companion_meeting_note_draft(meeting_id: str) -> dict[str, Any]:
    """Editable draft of the post-meeting note from the finalized transcript (#6764). Writes nothing."""

    from app.meeting_context.note_review import read_note_draft

    try:
        return read_note_draft(meeting_id, vault_root=_meeting_note_vault_root(write=False))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc


@router.post("/meeting-sidecar/{meeting_id}/note-proposals")
def create_companion_meeting_note_proposal(meeting_id: str, req: NoteProposalRequest) -> dict[str, Any]:
    """Build a transcript-verified proposal from the user's edited draft (#6764). Writes nothing."""

    from app.meeting_context.note_review import create_note_proposal

    try:
        return create_note_proposal(meeting_id, req, vault_root=_meeting_note_vault_root(write=False))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc


@router.post("/meeting-sidecar/{meeting_id}/note-proposals/{proposal_id}/accept")
def accept_companion_meeting_note_proposal(
    meeting_id: str, proposal_id: str, req: NoteAcceptRequest, request: Request
) -> dict[str, Any]:
    """The user's explicit acceptance: APPLY the stored proposal by id (#6764).

    Runs the governed write path (GOV human-decision token, WriteGuard, create-once write,
    authority receipt). A client never supplies the proposal body.
    """

    from app.meeting_context.note_review import accept_note_proposal, stored_target

    try:
        target = stored_target(meeting_id, proposal_id)
        vault_root = _meeting_note_vault_root(write=True)
        require_compatibility_write_target(request, vault_root / target)
        return accept_note_proposal(meeting_id, proposal_id, req, vault_root=vault_root)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to 404/409 or re-raised
        raise _note_review_error(exc) from exc


def _meeting_capture_refusal(exc: Exception) -> HTTPException:
    from app.heimdal.desktop_capture_start import CaptureStartRefused
    from app.meeting_context.capture_controller import MeetingCaptureControlError

    if isinstance(exc, CaptureStartRefused):
        return HTTPException(
            status_code=403,
            detail={"error": "capture_start_refused", "refusals": list(exc.decision.refusals)},
        )
    if isinstance(exc, MeetingCaptureControlError):
        return HTTPException(status_code=409, detail={"error": exc.code, "message": str(exc)})
    raise exc


@router.get("/meeting-capture")
def read_companion_meeting_capture() -> dict[str, Any]:
    """The desktop meeting's capture state and the notice a host shows before start (#6770)."""

    from app.meeting_context.capture_controller import MEETING_CAPTURE, notice_payload

    return {"capture": jsonable_encoder(MEETING_CAPTURE.status()), "notice": notice_payload()}


@router.post("/meeting-capture/start")
def start_companion_meeting_capture(
    req: MeetingCaptureStartRequest, request: Request
) -> dict[str, Any]:
    """Explicitly start a local desktop meeting behind the S2 notice gate (#6770).

    The consent receipt goes to the Companion's selected vault, which must be the configured
    meeting vault so the transcript can later be finalized there.
    """

    from app.api.meeting_capture_authority import compatibility_binding_id
    from app.heimdal import meeting_finalization
    from app.meeting_context.capture_controller import MEETING_CAPTURE

    vault_root = _meeting_note_vault_root(write=True)
    try:
        meeting_root = meeting_finalization.configured_meeting_vault_root()
    except meeting_finalization.MeetingFinalizationError:
        meeting_root = None
    if meeting_root is None or meeting_root.resolve() != vault_root.resolve():
        raise HTTPException(
            status_code=409,
            detail={
                "error": "meeting_vault_mismatch",
                "message": "Meetings are finalized into the configured meeting vault; select it first.",
            },
        )
    binding_id = compatibility_binding_id(vault_root)
    if binding_id is None:
        raise HTTPException(status_code=409, detail={"error": "active_context_write_unavailable"})
    require_compatibility_write_root(request, vault_root)
    try:
        status = MEETING_CAPTURE.start(
            explicit_user_start=req.explicit_user_start,
            notice_language=req.notice_language,
            acknowledged_notice_sha256=req.acknowledged_notice_sha256,
            title=req.title.strip(),
            agenda=req.agenda.strip(),
            vault_root=vault_root,
            vault_binding_id=binding_id,
            trace_id=request.headers.get("X-Trace-Id", ""),
        )
    except Exception as exc:  # noqa: BLE001 - mapped to 403/409 or re-raised
        raise _meeting_capture_refusal(exc) from exc
    return {"capture": jsonable_encoder(status)}


@router.post("/meeting-capture/pause")
def pause_companion_meeting_capture() -> dict[str, Any]:
    """Pause the desktop meeting: the microphone closes; nothing is written (#6770)."""

    from app.meeting_context.capture_controller import MEETING_CAPTURE

    try:
        return {"capture": jsonable_encoder(MEETING_CAPTURE.pause())}
    except Exception as exc:  # noqa: BLE001 - mapped to 409 or re-raised
        raise _meeting_capture_refusal(exc) from exc


@router.post("/meeting-capture/resume")
def resume_companion_meeting_capture() -> dict[str, Any]:
    """Resume a paused desktop meeting (#6770)."""

    from app.meeting_context.capture_controller import MEETING_CAPTURE

    try:
        return {"capture": jsonable_encoder(MEETING_CAPTURE.resume())}
    except Exception as exc:  # noqa: BLE001 - mapped to 409 or re-raised
        raise _meeting_capture_refusal(exc) from exc


@router.post("/meeting-capture/stop")
def stop_companion_meeting_capture(request: Request) -> dict[str, Any]:
    """Stop the desktop meeting and finalize its transcript under governed authority (#6770).

    Stopping the microphone never needs write authority. The transcript is written only when
    the Companion's selected vault is the meeting's own binding and the request's compatibility
    write context admits it, inside a GOV-token-bound window for the exact transcript locator.
    Otherwise the meeting is closed but not finalized, and a later stop finalizes it.
    """

    from app.api.meeting_capture_authority import compatibility_binding_id, governed_authorize
    from app.heimdal import meeting_finalization
    from app.meeting_context.capture_controller import MEETING_CAPTURE

    authorize = None
    binding_id = None
    root = _active_companion_vault_root_or_picker(require_initialized=True)
    if not isinstance(root, VaultSelectionRequiredResponse):
        binding_id = compatibility_binding_id(Path(root))
        if binding_id is not None:
            try:
                require_compatibility_write_root(request, Path(root))
                authorize = governed_authorize(
                    request,
                    binding_id=binding_id,
                    action=meeting_finalization.FINALIZATION_WRITE_ACTION,
                    write_class=meeting_finalization.FINALIZATION_WRITE_CLASS,
                )
            except Exception:  # noqa: BLE001 - no authority: stop anyway, finalize later
                logger.warning("meeting stop has no governed write authority", exc_info=True)
                authorize = None
    try:
        status = MEETING_CAPTURE.stop(vault_binding_id=binding_id, authorize=authorize)
    except Exception as exc:  # noqa: BLE001 - mapped to 409 or re-raised
        raise _meeting_capture_refusal(exc) from exc
    return {"capture": jsonable_encoder(status)}


@router.post(
    "/episode-debriefs/{debrief_id}/review",
    response_model=EpisodeDebriefReviewResponse | VaultSelectionRequiredResponse,
)
def post_companion_episode_debrief_review(
    debrief_id: str,
    req: EpisodeDebriefReviewRequest,
) -> EpisodeDebriefReviewResponse | VaultSelectionRequiredResponse:
    """Flip review_state (accept -> reviewed, dismiss -> archived); never deletes."""

    from app.episode_debrief.review import (
        DebriefDispositionConflictError,
        DebriefNotFoundError,
        DebriefReviewError,
        review_debrief,
    )

    vault_root = _active_companion_vault_root_or_picker(require_initialized=True)
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    try:
        # review_debrief asserts the guard before any path resolution or effect.
        result = review_debrief(debrief_id, req.disposition, vault_root=vault_root)
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "writeguard_blocked", "state": "blocked", "message": str(exc)},
        ) from exc
    except DebriefNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail={"error": "episode_debrief_not_found", "message": str(exc)},
        ) from exc
    except DebriefDispositionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "episode_debrief_already_disposed", "message": str(exc)},
        ) from exc
    except DebriefReviewError as exc:
        raise HTTPException(
            status_code=409, detail={"error": "episode_debrief_unreviewable", "message": str(exc)},
        ) from exc
    return EpisodeDebriefReviewResponse(**result)


@router.post(
    "/journaling/reflection/start",
    response_model=ReflectionStartResponse | VaultSelectionRequiredResponse,
)
def start_companion_reflection(
    req: ReflectionStartRequest,
) -> ReflectionStartResponse | VaultSelectionRequiredResponse:
    """Start only from an explicit Companion action on the active note."""
    safe_note_path = _validate_workspace_markdown_note_path(req.note_path)
    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_note_path,
        require_initialized=True,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    note_path = _find_workspace_note(vault_root, safe_note_path)
    if note_path is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "note_not_found",
                "message": "No note exists for the requested reflection note_path",
                "note_path": safe_note_path,
            },
        )
    context = VaultContext(
        status="selected",
        active_vault_path=str(vault_root),
        settings_path=str(vault_root / SETTINGS_DIR_NAME),
    )
    day_context = assemble_day_context(
        vault_context=context,
        for_date=req.for_date or _reflection_now().date(),
    )
    try:
        conversation = ReflectionConversationService(vault_root=vault_root).start(
            note_path=note_path,
            day_context=day_context,
        )
    except LLMError as exc:
        # Reflection is optional cognition; fail visibly and rely on the
        # service's pre-artifact opening order to avoid an empty transcript.
        raise HTTPException(
            status_code=503,
            detail={
                "error": "reflection_provider_unavailable",
                "message": str(exc),
            },
        ) from exc
    return ReflectionStartResponse(
        note_path=safe_note_path,
        session_id=conversation.session.session_id,
        session_log_path=conversation.session.log_path.relative_to(vault_root).as_posix(),
        opening_turn=conversation.opening_turn,
    )


@router.post(
    "/workspace/update",
    response_model=WorkspaceBodyUpdateResponse | VaultSelectionRequiredResponse,
)
def update_companion_workspace_note_body(
    req: WorkspaceBodyUpdateRequest,
) -> WorkspaceBodyUpdateResponse | VaultSelectionRequiredResponse:
    safe_active_note_path = _validate_workspace_markdown_note_path(req.active_note_path)
    safe_target_note_path = _validate_workspace_markdown_note_path(req.target_note_path)
    if safe_active_note_path != safe_target_note_path:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "active_note_scope_mismatch",
                "state": "blocked",
                "message": "Body update is scoped to the active note only.",
                "active_note_path": safe_active_note_path,
                "target_note_path": safe_target_note_path,
            },
        )

    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_active_note_path,
        require_initialized=True,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    note_path = _find_workspace_note(vault_root, safe_active_note_path)
    if note_path is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "note_not_found",
                "state": "failure",
                "message": "No note exists for the requested active note path.",
                "note_path": safe_active_note_path,
            },
        )

    writeguard_status = _writeguard_status()
    workspace_update = _workspace_update_capability(
        canvas_enabled=_truthy_env("CANVAS_ENABLED"),
        writeguard_status=writeguard_status,
    )
    if not workspace_update.available:
        writeguard_blocked = workspace_update.reason == "writeguard_blocked"
        error = (
            "writeguard_blocked"
            if writeguard_blocked
            else "workspace_update_unavailable"
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": error,
                "state": "blocked",
                "message": (
                    "WriteGuard blocked active-note body update."
                    if writeguard_blocked
                    else "Workspace update capability is disabled for this runtime."
                ),
                "reason": workspace_update.reason,
            },
        )

    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed("companion.workspace.update.active_note_body")
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "writeguard_blocked",
                "state": "blocked",
                "message": str(exc),
                "reason": exc.reason,
            },
        ) from exc

    original_content, expected_version = read_note_text_with_version(note_path)
    content_hash_before = _content_hash(original_content)
    if req.content_hash is not None and req.content_hash != content_hash_before:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "content_hash_mismatch",
                "state": "failure",
                "message": "Active note changed since it was loaded; refresh before updating.",
                "content_hash_before": content_hash_before,
            },
        )

    new_content = _compose_note_with_preserved_frontmatter(
        original_content=original_content,
        new_body=req.new_body,
    )
    # Shared knowledge-write seam (#3450): the active-note path is REWRITTEN-
    # classified, so it requires an expected_version. We already read
    # ``original_content`` above for the content-hash freshness check, so its
    # hash is the exact expected_version the filesystem seam recomputes.
    _write_rewritten_note_or_409(
        note_path,
        new_content,
        vault_root=vault_root,
        expected_version=expected_version,
    )
    updated_content = note_path.read_text(encoding="utf-8")
    content_hash_after = _content_hash(updated_content)
    return WorkspaceBodyUpdateResponse(
        ok=True,
        state="success",
        note_path=safe_active_note_path,
        reason="active_note_body_updated",
        content_hash_before=content_hash_before,
        content_hash_after=content_hash_after,
    )


class BodyUpdateRequest(BaseModel):
    note_path: str
    new_body: str


class BodyUpdateResponse(BaseModel):
    status: str
    note_path: str
    content_hash: str


@router.post(
    "/workspace/body",
    response_model=BodyUpdateResponse | VaultSelectionRequiredResponse,
)
def update_workspace_body(req: BodyUpdateRequest) -> BodyUpdateResponse | VaultSelectionRequiredResponse:
    if not _truthy_env("WORKSPACE_UPDATE_FLOW_ENABLED", default=False):
        raise HTTPException(
            status_code=403,
            detail={"error": "flow_disabled", "message": "WORKSPACE_UPDATE_FLOW_ENABLED is not set"},
        )
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed("companion.workspace.body")
    except WritesBlockedError as exc:
        raise HTTPException(
            status_code=403,
            detail={"error": "writes_blocked", "message": str(exc)},
        ) from exc

    safe_note_path = _validate_workspace_markdown_note_path(req.note_path)
    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_note_path,
        require_initialized=True,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    note_path = _find_workspace_note(vault_root, safe_note_path)
    if note_path is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "note_not_found", "message": "No note exists for the requested note_path"},
        )

    if _body_contains_frontmatter(req.new_body):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "frontmatter_in_body",
                "message": "new_body must not contain a frontmatter block; frontmatter is governed separately",
            },
        )

    current, expected_version = read_note_text_with_version(note_path)
    frontmatter_block, _ = _split_frontmatter(current)
    if frontmatter_block is not None:
        new_content = f"---{frontmatter_block}\n---\n{req.new_body}"
    else:
        new_content = req.new_body if req.new_body.endswith("\n") else req.new_body + "\n"

    # Shared knowledge-write seam (#3450): this path is REWRITTEN-classified,
    # so it requires an expected_version. ``current`` was just read above, so
    # its hash is the exact expected_version the filesystem seam recomputes.
    _write_rewritten_note_or_409(
        note_path,
        new_content,
        vault_root=vault_root,
        expected_version=expected_version,
    )

    written = note_path.read_text(encoding="utf-8")
    return BodyUpdateResponse(
        status="ok",
        note_path=safe_note_path,
        content_hash=_content_hash(written),
    )


class NoteSaveRequest(BaseModel):
    note_path: str
    new_body: str
    # Optional optimistic-concurrency token: the content_hash the editor loaded
    # with. When provided and stale, the save is refused so a concurrent change
    # is not clobbered. Omit to force-save.
    expected_content_hash: str | None = None


class NoteSaveResponse(BaseModel):
    status: str
    note_path: str
    content_hash: str


@router.post(
    "/note/save",
    response_model=NoteSaveResponse | VaultSelectionRequiredResponse,
)
def save_note_body(
    req: NoteSaveRequest, request: Request
) -> NoteSaveResponse | VaultSelectionRequiredResponse:
    """Human-initiated direct edit of the active note body.

    This is a first-class human operation over the user's own vault. It is
    intentionally **not** gated by ``CANVAS_ENABLED`` or
    ``WORKSPACE_UPDATE_FLOW_ENABLED`` (those govern AI/Canvas-mediated writes,
    not the human typing in their own note) and does not route through the
    Canvas-session/active-note-body-update state machine.

    The only retained guard is the runtime-health write block — pure data-safety
    that refuses writes while the runtime is in a broken/degraded state — which
    never trips in normal operation. Frontmatter is preserved verbatim; the body
    must not carry its own frontmatter block.
    """
    reject_scoped_vault_mutation(request)
    try:
        DEFAULT_WRITE_GUARD.assert_writes_allowed("companion.note.human_edit")
    except WritesBlockedError as exc:
        # 409: transient runtime-health state, not a permission denial.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "runtime_write_blocked",
                "message": str(exc),
                "state": exc.state,
            },
        ) from exc
    except Exception:
        # The health snapshot could not even be evaluated (e.g. a minimally
        # configured vault). The human-edit path fails open — this courtesy
        # data-safety net must never block the user from editing their own note.
        # formal-model.md F-C: owner-decided to keep this fail-open (epic #2778
        # chat decision, 2026-08-02) — not a pending decision, current behavior stands.
        pass

    safe_note_path = _validate_workspace_markdown_note_path(req.note_path)
    vault_root = _active_companion_vault_root_or_picker(
        requested_note_path=safe_note_path,
        require_initialized=True,
    )
    if isinstance(vault_root, VaultSelectionRequiredResponse):
        return vault_root
    # Pre-05C seal: the resolved write target must be the sealed compatibility
    # binding (and, on the compatibility route, the precondition's binding).
    require_compatibility_write_root(request, vault_root)
    note_path = _find_workspace_note(vault_root, safe_note_path)
    if note_path is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "note_not_found", "message": "No note exists for the requested note_path"},
        )

    if _body_contains_frontmatter(req.new_body):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "frontmatter_in_body",
                "message": "new_body must not contain a frontmatter block; frontmatter is preserved automatically",
            },
        )

    current, expected_version = read_note_text_with_version(note_path)
    if req.expected_content_hash and _content_hash(current) != req.expected_content_hash:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "content_hash_mismatch",
                "message": "The note changed since you opened it. Reload to pick up the latest, then re-apply your edit.",
                "content_hash": _content_hash(current),
            },
        )

    frontmatter_inner, _ = _split_frontmatter(current)
    if frontmatter_inner is not None:
        new_content = f"---{frontmatter_inner}\n---\n{req.new_body}"
    else:
        new_content = req.new_body if req.new_body.endswith("\n") else req.new_body + "\n"

    # Shared knowledge-write seam (#3450): this path is REWRITTEN-classified,
    # so it requires an expected_version. ``current`` was just read above
    # (and already validated against ``expected_content_hash`` when the
    # caller supplied one), so its hash is the exact expected_version the
    # filesystem seam recomputes.
    _write_rewritten_note_or_409(
        note_path,
        new_content,
        vault_root=vault_root,
        expected_version=expected_version,
    )

    written = note_path.read_text(encoding="utf-8")
    return NoteSaveResponse(
        status="ok",
        note_path=safe_note_path,
        content_hash=_content_hash(written),
    )


@router.post(
    "/note/save/compatibility",
    response_model=NoteSaveResponse,
    dependencies=[Depends(require_compatibility_mutation)],
)
def save_note_body_compatibility(
    req: NoteSaveRequest, request: Request
) -> NoteSaveResponse | VaultSelectionRequiredResponse:
    """Callable migrated route; shipped client activation belongs to #3860."""

    return save_note_body(req, request)


# ---------------------------------------------------------------------------
# Memory candidate review-queue endpoints (#1792, SEP-09a)
#
# Bounded read + governed review outcomes over the existing
# ``agent_memory.review_queue`` machinery. Accept promotes only through
# ``app.agent_memory.promotion`` per ADR-0009 — no new promotion path. Reject
# and revise are durable, receipt-bearing review outcomes whose receipts are
# the frozen ``PromotedMemory`` artifacts produced by that runtime machinery;
# the endpoints fabricate nothing. Defer is non-terminal queue bookkeeping:
# the candidate stays pending, no semantic transition occurs, and no receipt
# is produced or invented. The orientation seam (intent emission) is unchanged.
# ---------------------------------------------------------------------------

MEMORY_REVIEW_QUEUE_SOURCE = ORIENTATION_MEMORY_INTENT_TARGET_QUEUE
MEMORY_REVIEW_CALLOUT = "Unreviewed memory is not semantic authority."


class MemoryReviewAuthorityPosture(BaseModel):
    """Server-declared authority posture for a pending candidate.

    A candidate is a proposal. Until an explicit review decision is recorded
    through the governed boundary it carries no semantic authority.
    """

    authority: Literal["non_authoritative"] = "non_authoritative"
    authority_role: Literal["candidate"] = "candidate"
    review_posture: str
    semantic_authority: Literal[False] = False


class MemoryReviewQueueCandidate(BaseModel):
    """Bounded review projection of one pending candidate.

    Mirrors the field set the review boundary already admits via the
    agent-memory posture projection (``VaultAgentMemoryPostureItemState``):
    identity, title, provenance, and proposed class — never ``content``.
    """

    candidate_id: str
    title: str
    why_now: str
    proposed_memory_type: str
    inferred: bool
    source_refs: list[str] = Field(default_factory=list)
    derived_from: str | None = None
    generated_by: str | None = None
    revision_of: str | None = None
    authority_posture: MemoryReviewAuthorityPosture


class MemoryReviewQueueResponse(BaseModel):
    source: Literal["agent_memory.review_queue"] = "agent_memory.review_queue"
    review_callout: str = MEMORY_REVIEW_CALLOUT
    pending_count: int
    candidates: list[MemoryReviewQueueCandidate] = Field(default_factory=list)
    source_ref: WorkspaceOrientationSourceRef


class MemoryReviewRevisionPayload(BaseModel):
    """Reviewer-authored revision input for the ``revise`` outcome.

    Fields left unset inherit from the original candidate so provenance is
    never dropped during revision.
    """

    title: str | None = None
    content: str | None = None
    memory_type: MemoryType | None = None


class MemoryReviewDecisionRequest(BaseModel):
    action: Literal["accept", "reject", "revise", "defer"]
    reviewed_by: str = ""
    notes: str | None = None
    revision: MemoryReviewRevisionPayload | None = None


class MemoryReviewReceipt(BaseModel):
    """Projection of the frozen ``PromotedMemory`` audit artifact.

    Every field is copied from the runtime artifact produced by the governed
    machinery; the endpoint never mints receipt identity or outcome.
    """

    receipt_id: str
    kind: Literal["agent_memory.review_decision"] = "agent_memory.review_decision"
    source: Literal["agent_memory.promotion"] = "agent_memory.promotion"
    outcome: str
    candidate_id: str
    decided_by: str
    decided_at: str
    decision_notes: str | None = None
    revision_of: str | None = None
    recorded_at: str


class MemoryMaterializationProjection(BaseModel):
    """Projection of the durable-materialization outcome for an accepted memory.

    Copied from the runtime ``MemoryMaterializationResult``; the endpoint never
    mints materialization identity or outcome. ``terminal`` reflects whether the
    promotion decision was marked terminal after a successful durable write.
    """

    status: str
    artifact_path: str | None = None
    receipt_id: str | None = None
    terminal: bool


class MemoryReviewDecisionResponse(BaseModel):
    status: Literal["accepted", "rejected", "revised", "deferred"]
    candidate_id: str
    candidate_pending: bool
    receipt: MemoryReviewReceipt | None = None
    revision_candidate_id: str | None = None
    materialization: MemoryMaterializationProjection | None = None
    detail: str | None = None


def _memory_review_why_now(entry: ReviewEntry) -> str:
    candidate = entry.candidate
    posture = "inferred" if candidate.inferred else "asserted"
    origin = candidate.generated_by or candidate.derived_from or "an unattributed runtime source"
    reason = (
        f"Awaiting explicit review: {posture} {candidate.memory_type.value} candidate "
        f"from {origin}. {MEMORY_REVIEW_CALLOUT}"
    )
    if entry.revision_of:
        reason += f" Revision of candidate {entry.revision_of}."
    return reason


def _memory_review_candidate_projection(entry: ReviewEntry) -> MemoryReviewQueueCandidate:
    candidate = entry.candidate
    return MemoryReviewQueueCandidate(
        candidate_id=candidate.candidate_id,
        title=candidate.title,
        why_now=_memory_review_why_now(entry),
        proposed_memory_type=candidate.memory_type.value,
        inferred=candidate.inferred,
        source_refs=list(candidate.source_refs),
        derived_from=candidate.derived_from,
        generated_by=candidate.generated_by,
        revision_of=entry.revision_of,
        authority_posture=MemoryReviewAuthorityPosture(review_posture=entry.review_posture),
    )


def _memory_review_receipt_projection(promoted: PromotedMemory) -> MemoryReviewReceipt:
    return MemoryReviewReceipt(
        receipt_id=promoted.promotion_id,
        outcome=promoted.outcome.value,
        candidate_id=promoted.candidate.candidate_id,
        decided_by=promoted.decided_by,
        decided_at=_orientation_iso(promoted.decided_at) or promoted.decided_at.isoformat(),
        decision_notes=promoted.decision_notes,
        revision_of=promoted.revision_of,
        recorded_at=_orientation_iso(promoted.promoted_at) or promoted.promoted_at.isoformat(),
    )


def _memory_materialization_projection(
    result: MemoryMaterializationResult,
) -> MemoryMaterializationProjection:
    return MemoryMaterializationProjection(
        status=result.status,
        artifact_path=result.artifact_path,
        receipt_id=result.receipt_id,
        terminal=result.terminal,
    )


def _memory_review_get_entry(queue: MemoryCandidateReviewQueue, candidate_id: str) -> ReviewEntry:
    try:
        return queue.get(candidate_id)
    except ReviewQueueError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "candidate_not_found",
                "message": f"no candidate in review queue: {candidate_id}",
            },
        ) from exc


def _memory_review_decide(
    queue: MemoryCandidateReviewQueue,
    candidate_id: str,
    decision: ReviewDecision,
    *,
    reviewed_by: str,
    notes: str | None,
    revision: MemoryCandidate | None = None,
) -> ReviewEntry:
    """Record the decision through the governed queue boundary.

    ``ReviewQueueError`` (blank reviewer, already-decided entry, revision id
    collisions) is the governed boundary refusing the decision; it surfaces as
    a 409 with no transition recorded.
    """

    try:
        return queue.decide(
            candidate_id,
            decision,
            decided_by=reviewed_by,
            notes=notes,
            revision=revision,
        )
    except ReviewQueueError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "review_decision_refused", "message": str(exc)},
        ) from exc


def _memory_review_record_decision(
    store: ReviewDecisionStore,
    entry: ReviewEntry,
    *,
    vault_context: VaultContext,
    channel: str,
    queue: MemoryCandidateReviewQueue,
    original_entry: ReviewEntry,
    revision_candidate_id: str | None = None,
) -> ReviewDecisionRecord:
    try:
        return store.record_decision(
            entry,
            vault_context=vault_context,
            channel=channel,
        )
    except ReviewDecisionStoreError as exc:
        queue.rollback_persistence_refusal(
            original_entry,
            revision_candidate_id=revision_candidate_id,
        )
        raise HTTPException(
            status_code=409,
            detail={"error": "review_decision_conflict", "message": str(exc)},
        ) from exc


def _memory_review_revision_candidate(
    entry: ReviewEntry, payload: MemoryReviewRevisionPayload | None
) -> MemoryCandidate:
    """Build the revised candidate sent back for review.

    Reviewer-authored overrides apply on top of the original candidate;
    provenance fields are always inherited and ``correction_of`` preserves the
    evidence chain back to the original.
    """

    original = entry.candidate
    overrides = payload or MemoryReviewRevisionPayload()
    return MemoryCandidate(
        title=overrides.title or original.title,
        memory_type=overrides.memory_type or original.memory_type,
        inferred=original.inferred,
        content=overrides.content if overrides.content is not None else original.content,
        confidence=original.confidence,
        source_refs=list(original.source_refs),
        derived_from=original.derived_from,
        generated_by=original.generated_by,
        scope_id=original.scope_id,
        correction_of=original.candidate_id,
    )


@router.get("/memory/review-queue", response_model=MemoryReviewQueueResponse)
@_scoped_companion_read
def get_memory_review_queue(
    x_active_context_session: str | None = Header(default=None),
    x_active_context_override: str | None = Header(default=None),
) -> MemoryReviewQueueResponse:
    """Bounded read over pending memory candidates awaiting review.

    A carrier-bearing request (a present header, even a blank one, is scoped and is
    resolved by ``_scoped_companion_read``) reads only the request binding's
    candidates (MVR-05B4c1). The two header parameters are retained only so direct
    in-process callers keep their positional signature; ``Header(...)`` defaults
    are not values, and the carrier is resolved by the decorator's dependency,
    never from these parameters.
    """

    scoped = _SCOPED_COMPANION_READ.get()
    queue = (
        _scoped_memory_review_queue(scoped)
        if scoped is not None
        else _orientation_memory_review_queue()
    )
    candidates = [_memory_review_candidate_projection(entry) for entry in queue.pending()]
    return MemoryReviewQueueResponse(
        pending_count=len(candidates),
        candidates=candidates,
        source_ref=_orientation_source_ref(
            "agent_memory.review_queue",
            MEMORY_REVIEW_QUEUE_SOURCE,
            "memory candidate review queue",
        ),
    )


@router.post(
    "/memory/review-queue/{candidate_id}/decision",
    response_model=MemoryReviewDecisionResponse | VaultSelectionRequiredResponse,
    response_model_exclude_none=False,
)
def post_memory_review_decision(
    candidate_id: str, req: MemoryReviewDecisionRequest
) -> MemoryReviewDecisionResponse | VaultSelectionRequiredResponse:
    """Record a governed review outcome (accept/reject/revise) or defer."""

    queue = _orientation_memory_review_queue()
    entry = _memory_review_get_entry(queue, candidate_id)

    if req.action == "defer":
        # Non-terminal queue bookkeeping: the candidate stays pending, no
        # semantic transition is recorded, and no receipt is produced.
        if entry.status is not ReviewStatus.PENDING:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "candidate_already_decided",
                    "message": f"candidate already decided: {candidate_id}",
                },
            )
        return MemoryReviewDecisionResponse(
            status="deferred",
            candidate_id=candidate_id,
            candidate_pending=True,
            receipt=None,
            detail=(
                "Deferred: candidate remains pending in agent_memory.review_queue; "
                "no review decision was recorded and no receipt exists."
            ),
        )

    if (
        req.action == "accept"
        and entry.candidate.memory_type is MemoryType.SEMANTIC_MEMORY
        and validated_memory_scope_id(entry.scope_id) is None
    ):
        # A semantic promotion without an explicit scope can never be
        # materialized or safely admitted to bound recall. Refuse before the
        # queue transition and durable decision write so the candidate remains
        # actionable instead of becoming a permanently non-materializable
        # accepted decision.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "promotion_refused",
                "message": (
                    "semantic promotion requires a valid candidate.scope_id; "
                    "no review decision was recorded"
                ),
            },
        )

    vault_context = _memory_review_vault_context()
    selection_required = _memory_review_selection_required_response(vault_context)
    if selection_required is not None:
        return selection_required
    channel = _memory_review_channel()
    decision_store = _memory_review_decision_store()

    if req.action == "accept":
        # Dry-run the governed promotion gate on a frozen copy before
        # recording the decision, so a runtime refusal (e.g. semantic
        # promotion without stricter evidence) leaves the candidate pending
        # instead of half-recorded as promoted.
        trial = entry.model_copy(
            update={
                "status": ReviewStatus.PROMOTED,
                "decision": ReviewDecision.PROMOTE,
                "decided_by": req.reviewed_by or "reviewer:unspecified",
                "decided_at": datetime.datetime.now(datetime.timezone.utc),
            }
        )
        try:
            promote_memory_candidate(trial)
        except PromotionError as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "promotion_refused", "message": str(exc)},
            ) from exc
        decided = _memory_review_decide(
            queue,
            candidate_id,
            ReviewDecision.PROMOTE,
            reviewed_by=req.reviewed_by,
            notes=req.notes,
        )
        persisted_decision = _memory_review_record_decision(
            decision_store,
            decided,
            vault_context=vault_context,
            channel=channel,
            queue=queue,
            original_entry=entry,
        )
        effective_decided = decided.model_copy(
            update={
                "decided_by": persisted_decision.decided_by,
                "decided_at": persisted_decision.decided_at,
                "decision_notes": persisted_decision.decision_notes,
            }
        )
        promoted = promote_memory_candidate(effective_decided)
        # Materialize the accepted candidate into the vault. For semantic
        # candidates this writes the agent-promoted artifact through WriteGuard,
        # appends the promotion receipt, and marks the stored decision terminal.
        # If the durable write is blocked (e.g. WriteGuard safe-mode), the
        # promotion stays non-terminal/actionable and the response reports the
        # candidate is still pending materialization rather than failing the
        # accept outright.
        try:
            materialization = materialize_promoted_memory(
                effective_decided,
                vault_context=vault_context,
                channel=channel,
                decision_store=decision_store,
            )
            materialization_projection = _memory_materialization_projection(materialization)
            candidate_pending = not materialization.terminal
        except MemoryMaterializationError as exc:
            materialization_projection = MemoryMaterializationProjection(
                status="blocked",
                artifact_path=None,
                receipt_id=None,
                terminal=False,
            )
            candidate_pending = True
            # The durable write was blocked (e.g. WriteGuard safe-mode). The
            # durable decision store keeps the promote decision non-terminal, but
            # the live in-memory entry has already transitioned to PROMOTED.
            # Reset it to PENDING so the candidate stays on the live review
            # drawer and the reviewer can retry the accept without a restart.
            queue.reset_to_pending(candidate_id)
            logger.warning(
                "memory materialization blocked for candidate %s: %s",
                candidate_id,
                exc,
            )
        return MemoryReviewDecisionResponse(
            status="accepted",
            candidate_id=candidate_id,
            candidate_pending=candidate_pending,
            receipt=_memory_review_receipt_projection(promoted),
            materialization=materialization_projection,
        )

    if req.action == "reject":
        decided = _memory_review_decide(
            queue,
            candidate_id,
            ReviewDecision.REJECT,
            reviewed_by=req.reviewed_by,
            notes=req.notes,
        )
        _memory_review_record_decision(
            decision_store,
            decided,
            vault_context=vault_context,
            channel=channel,
            queue=queue,
            original_entry=entry,
        )
        rejected = reject_memory_candidate(decided)
        return MemoryReviewDecisionResponse(
            status="rejected",
            candidate_id=candidate_id,
            candidate_pending=False,
            receipt=_memory_review_receipt_projection(rejected),
        )

    # revise
    revision_candidate = _memory_review_revision_candidate(entry, req.revision)
    decided = _memory_review_decide(
        queue,
        candidate_id,
        ReviewDecision.REVISE,
        reviewed_by=req.reviewed_by,
        notes=req.notes,
        revision=revision_candidate,
    )
    _memory_review_record_decision(
        decision_store,
        decided,
        vault_context=vault_context,
        channel=channel,
        queue=queue,
        original_entry=entry,
        revision_candidate_id=revision_candidate.candidate_id,
    )
    revision_entry = queue.get(revision_candidate.candidate_id)
    revised = revise_memory_candidate(decided, revision_entry)
    return MemoryReviewDecisionResponse(
        status="revised",
        candidate_id=candidate_id,
        candidate_pending=False,
        receipt=_memory_review_receipt_projection(revised),
        revision_candidate_id=revision_candidate.candidate_id,
    )


__all__ = ["router"]
