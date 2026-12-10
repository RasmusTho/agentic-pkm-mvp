from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class IngestionPlaneStatus(BaseModel):
    plane: str
    last_run_at: datetime | None = None
    last_run_ok: bool | None = None
    scanned: int | None = None
    ingested: int | None = None
    errors: int | None = None
    malformed: int | None = None


class StoreStatus(BaseModel):
    name: str
    object_count: int
    last_ingest_at: datetime | None = None
    last_error_at: datetime | None = None


class IngestionStatus(BaseModel):
    last_run_at: datetime | None = None
    last_run_ok: bool | None = None
    last_error_message: str | None = None
    total_scanned: int = 0
    total_ingested: int = 0
    total_errors: int = 0
    total_malformed: int = 0
    planes: list[IngestionPlaneStatus] = Field(default_factory=list)


class AskStatus(BaseModel):
    total_queries_24h: int
    avg_latency_ms_24h: float | None = None
    error_count_24h: int = 0


class IntentStatus(BaseModel):
    promote_created_total: int | None = 0
    promote_created_24h: int | None = 0
    source_path: str | None = None


class EventCounters(BaseModel):
    watcher_runs_total: int | None = 0
    watcher_runs_24h: int | None = 0
    panel_runs_total: int | None = 0
    panel_runs_24h: int | None = 0
    promote_created_total: int | None = 0
    promote_created_24h: int | None = 0
    promotion_executed_total: int | None = 0
    promotion_executed_24h: int | None = 0
    ingest_runs_by_plane: dict[str, int] = Field(default_factory=dict)
    source_path: str | None = None


class DeliverySLAStatus(BaseModel):
    outcomes_total: dict[str, int] | None = Field(default_factory=dict)
    source_path: str | None = None


class IndexStatus(BaseModel):
    status: str | None = None
    issues: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    backend: str | None = None
    expected_identity: Dict[str, Any] | None = None
    stored_identity: Dict[str, Any] | None = None
    rebuild_required: bool | None = None


class PanelDiagnostics(BaseModel):
    resolved_panel_actions_root: str | None = None
    panel_actions_mappings_count: int = 0
    panel_actions_ids_sample: list[str] = Field(default_factory=list)
    has_promote_evergreen_mapping: bool = False
    last_panel_mapping_load_error: str | None = None
    source_paths: list[str] = Field(default_factory=list)
    source_mtimes: list[str | None] = Field(default_factory=list)
    combined_sha256: str | None = None
    staging_proposal_store_mode: str | None = None
    staging_idempotency_store_mode: str | None = None
    staging_store_degraded: bool = False
    staging_store_degraded_reason: str | None = None
    staging_store_path: str | None = None
    pending_staged_proposals: int = 0
    panel_confirm_idempotency_keys: int = 0


class WriteGuardStatus(BaseModel):
    writes_allowed: bool | None = None
    mode: str | None = None


class OutboxLagStatus(BaseModel):
    outbox_events: int | None = None
    worker_processed_total: int | None = None
    pending_estimate: int | None = None


class EventsLogStatus(BaseModel):
    path: str | None = None
    total_lines: int | None = None


class WorkerQueueStatus(BaseModel):
    mode: str
    pending: int | None = None
    processed_total: int | None = None
    source_path: str | None = None


class ViewFreshnessStatus(BaseModel):
    state: str
    reason: str | None = None
    sources: list[str] = Field(default_factory=list)


class InstanceProvenanceStatus(BaseModel):
    instance_id: str
    instance_role: str
    environment: str


class ContextDimensionsStatus(BaseModel):
    scope: str
    sphere_memberships: list[str] = Field(default_factory=list)
    situated_identity: str | None = None


class WatcherLifecycleStatus(BaseModel):
    panel_changed_total: int | None = None
    panel_emitted_total: int | None = None
    panel_rate_limited_total: int | None = None
    panel_last_emitted_event_at: str | None = None
    panel_last_trace_id: str | None = None
    ingest_changed_total: int | None = None
    ingest_emitted_total: int | None = None
    ingest_rate_limited_total: int | None = None
    last_panel_run_at: str | None = None
    last_panel_run_actions_count: int | None = None
    last_panel_run_executed_count: int | None = None
    last_panel_run_summary: str | None = None


class WatcherAutomationStatus(BaseModel):
    auto_exec_enabled: bool = False
    mode: str = "emit-only"
    source: str = "settings_default"
    env_key: str | None = None
    raw_value: str | None = None
    default_enabled: bool | None = None
    allowed_actions: list[str] = Field(default_factory=list)
    invalid_allowed_actions: list[str] = Field(default_factory=list)
    source_path: str | None = None
    source_mtime: str | None = None
    source_sha256: str | None = None
    tick_log_path: str | None = None
    panel_event_log_path: str | None = None
    writes_allowed: bool | None = None
    write_guard_mode: str | None = None
    last_tick_timestamp: str | None = None
    last_tick_panel_candidates: int | None = None
    last_tick_panel_skipped_policy: int | None = None
    last_tick_panel_skipped_auto_exec: int | None = None
    last_run_skipped_dedup: int | None = None
    last_run_skipped_idempotent: int | None = None
    last_run_skipped_writes_blocked: int | None = None
    last_run_skipped_allowed_actions: int | None = None


class IntegratedRuntimeCapabilityStatus(BaseModel):
    tier: str
    state: str
    reasons: list[str] = Field(default_factory=list)


class HeimdalIngressStatus(BaseModel):
    """Startup-preflight availability of the governed ingress lanes (#4422, #4492).

    Carries availability only — never key material. ``lanes`` maps
    media_ingress/screen_capture to "available" or "unavailable".
    ``raw_liveness_schema_available`` is the migration-owned raw-state
    authority precondition for both lanes; ``media_consent_grant_available``
    is the media lane's additional standing-grant precondition. ``detail`` is
    a comma-joined list of named detail classes, because more than one
    precondition can fail at once.
    """

    raw_store_key_available: bool
    raw_liveness_schema_available: bool
    # Required, mirroring `IngressPreflightResult`: a defaulted `True` would let
    # an omitted precondition render as available on the status surface.
    media_consent_grant_available: bool
    lanes: Dict[str, str] = Field(default_factory=dict)
    detail: str = ""
    checked_at: Optional[datetime] = None


class YouTubeSyncStatus(BaseModel):
    """Typed optional YSS-09 projection carried by ``SystemStatus``."""

    status: str = "degraded"
    ok: bool = False
    reason_code: str | None = None
    reason_codes: list[str] = Field(default_factory=list)
    enabled: bool = False
    runner_enabled: bool = False
    auth: Dict[str, Any] = Field(default_factory=dict)
    auth_status: str | None = None
    auth_reason_code: str | None = None
    token_store_key_present: bool = False
    sources: Dict[str, Any] = Field(default_factory=dict)
    # ``None`` means the store could not be read, as distinct from zero.
    sources_total: int | None = 0
    sources_enabled: int | None = 0
    sources_degraded: int | None = 0
    queue: Dict[str, Any] = Field(default_factory=dict)
    queue_depth: int | None = 0
    dead_letters: int | None = 0
    health_contract: Dict[str, Any] = Field(default_factory=dict)
    quota: Dict[str, Any] = Field(default_factory=dict)
    last_tick_at: str | None = None
    last_success_at: str | None = None
    latest_error: Dict[str, str] | None = None
    runner_offline: bool = False
    staleness_seconds: int | None = None
    channel: str | None = None
    channel_database: str | None = None
    suggested_actions: list[Dict[str, str]] = Field(default_factory=list)

    def __getitem__(self, key: str) -> Any:
        """Keep CLI/test callers able to inspect the JSON-shaped projection."""
        return getattr(self, key)


class SystemStatus(BaseModel):
    timestamp: datetime
    environment: str
    sot_version: str  # legacy alias for baseline SoT
    sot_baseline_version: str
    sot_forward_line_version: str
    sot_label: str
    feature_line_version: Optional[str] = None
    active_features: List[str] = Field(default_factory=list)
    stores: list[StoreStatus]
    ingestion: IngestionStatus
    ask: AskStatus
    intents: Optional[IntentStatus] = None
    events: Optional[EventCounters] = None
    delivery_sla: Optional[DeliverySLAStatus] = None
    index: Optional[IndexStatus] = None
    panel_diagnostics: Optional[PanelDiagnostics] = None
    write_guard: Optional[WriteGuardStatus] = None
    outbox_lag: Optional[OutboxLagStatus] = None
    events_log: Optional[EventsLogStatus] = None
    worker_queue: Optional[WorkerQueueStatus] = None
    view_freshness: Optional[ViewFreshnessStatus] = None
    watcher_automation: Optional[WatcherAutomationStatus] = None
    watcher_lifecycle: Optional[WatcherLifecycleStatus] = None
    instance_provenance: Optional[InstanceProvenanceStatus] = None
    context_dimensions: Optional[ContextDimensionsStatus] = None
    v6_0_seams: Optional[Dict[str, str]] = None
    integrated_runtime_v1: Optional[Dict[str, IntegratedRuntimeCapabilityStatus]] = None
    heimdal_ingress: Optional[HeimdalIngressStatus] = None
    youtube_sync: Optional[YouTubeSyncStatus] = None


__all__ = [
    "HeimdalIngressStatus",
    "YouTubeSyncStatus",
    "IngestionPlaneStatus",
    "StoreStatus",
    "IngestionStatus",
    "AskStatus",
    "IntentStatus",
    "EventCounters",
    "DeliverySLAStatus",
    "IndexStatus",
    "PanelDiagnostics",
    "WriteGuardStatus",
    "OutboxLagStatus",
    "EventsLogStatus",
    "WorkerQueueStatus",
    "ViewFreshnessStatus",
    "InstanceProvenanceStatus",
    "WatcherAutomationStatus",
    "WatcherLifecycleStatus",
    "ContextDimensionsStatus",
    "IntegratedRuntimeCapabilityStatus",
    "SystemStatus",
]
