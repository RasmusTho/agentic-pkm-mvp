from __future__ import annotations

import errno
import hashlib
import logging
import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import UUID

from app.components.concurrency import EventDedupStore
from app.components.dispatch_failure import DispatchFailure, classify_dispatch_failure
from app.events.sync import SyncChainCorrelationData, SyncLatencySummaryEvent
from app.events.types import (
    INGEST_OBJECT_CREATED,
    INGEST_OBJECT_DELETED,
    INGEST_VAULT_CHANGED,
    KNOWLEDGE_ACQUISITION_STAGE_COMPLETED,
    KNOWLEDGE_ACQUISITION_STAGE_DEAD_LETTERED,
    NOTE_MOVE_WORKBENCH,
    PANEL_SCAN_REQUESTED,
    PROMOTE_INTENT_CREATED,
)
from app.events.schema import make_outbox_event
from app.events.provenance import EventProvenance
from app.events.topic_schema_registry import (
    LEGACY_UNTAGGED_V0,
    TopicSchemaViolation,
    baseline_schema_ref,
    dispatch_schema_ref,
    is_registered_topic,
    resolve_payload_schema_version,
    validate_topic_payload,
)
from app.instance.binding_ids import COMPATIBILITY_BINDING_ID
from app.instance.scalar_binding_runtime import (
    resolve_background_worker_runtime,
    resolve_scalar_binding_runtime,
)
from app.knowledge.profile_authority_store import assert_profile_note_ingestible
from app.knowledge.write_ops import read_note_text_with_version
from app.objects import resolve_canonical_object_id
from app.outbox.events import INDEX_EMBEDDING_REQUESTED
from app.observability.logging_setup import configure_json_logging
from app.observability.tracer import start_span
from app.runtime.worker_heartbeat import resolve_worker_heartbeat_path, write_worker_heartbeat
from app.workers.metrics import (
    WORKER_LAST_TICK_TIMESTAMP,
    WORKER_PROCESSED,
    maybe_start_worker_metrics_server,
)
from app.services.outbox_envelope_preflight import (
    OutboxEnvelopeUpgradeBlocked,
    require_upgrade_drained,
)
from app.workers.outbox_binding_gate import (
    eligible_worker_bindings,
    required_worker_binding_stamp,
    worker_effect_window,
)
from app.services.indexer import (
    handle_ingest_object_created,
    watched_note_ingest_object,
    purge_object_vectors,
    resolve_event_object_id,
)
from app.rebuildability import canonical_product_body_text, parse_bounded_frontmatter
from app.services.companion_note import (
    CompanionNote,
    companion_path,
    is_companion_path,
    read_companion,
    scan_attachments,
    write_companion,
)
from app.settings.runtime import get_settings_bundle
from app.services.note_uuid import ensure_note_uuid, is_read_only_derived_artifact
from app.outbox.durable import (
    ack_outbox,
    begin_singleton_effect_attempt,
    bootstrap,
    bump_index_preflight_attempts,
    bump_outbox_attempts,
    count_deferred_outbox_rows,
    derive_idempotency_key,
    open_outbox_txn_conn,
    payload_fingerprint,
    poll_outbox_one,
    write_outbox_event,
)
from app.outbox.claims import OutboxClaim, STORE_ATOMIC_DISPATCH_TOPICS
from app.outbox.dispatch_topics import SINGLETON_EFFECT_TOPICS
from app.outbox.diagnostics import append_jsonl_outbox_event
from app.vault.paths import NoVaultSelectedError
from app.events.models import new_event
from scripts.yaml_roundtrip import load_frontmatter

logger = logging.getLogger(__name__)
_UNKNOWN_INSTANCE = "unknown"
OUTBOX_EVENT_DEAD_LETTERED = "outbox.event.dead_lettered"

# KA-07 (#3107): observability signals emitted by the stage-event consumer
# route below. Distinct from the KA-06 producer topics
# (`knowledge_acquisition.stage.completed` / `...dead_lettered`, which this
# worker now dispatches) -- these are the WORKER's own audit trail of having
# handled one of those events, mirroring `OUTBOX_EVENT_DEAD_LETTERED` above
# (the worker's dispatch-poison signal) rather than reusing the KA producer's
# topic name for a different concern.
KA_CANDIDATE_READY_FOR_TRIAGE = "knowledge_acquisition.candidate.ready_for_triage"
KA_STAGE_DEAD_LETTER_SURFACED = "knowledge_acquisition.stage.dead_letter_surfaced"

# In-process redelivery-window guard for the two KA consumer signals' JSONL
# audit append, mirroring `app.outbox.events._AUDIT_EMISSION_DEDUP` and this
# module's own `_PANEL_LATENCY_SUMMARY_DEDUP`: a fast-path window, not the
# durable idempotency source of truth (that is the DB-outbox row's
# deterministic `id` + `ON CONFLICT DO NOTHING` when the DB outbox is
# enabled). Without this gate the JSONL sink (unlike the DB outbox) has no
# dedup of its own and would grow one line per redelivery even though the
# durable DB row still converges to one.
_KA_CONSUMER_SIGNAL_DEDUP = EventDedupStore()

# In-process dedup for the `sync.latency.summary` audit emission in
# `handle_panel_scan_requested` (#2881). This JSONL append is unconditional
# per dispatch with a fresh random `event_id`, so a redelivered
# `panel.scan.requested` row previously appended a second summary line for
# the SAME observation. Keyed on `(note_uuid, scan_requested_ts,
# file_detection_ts)` -- the observation's own stable timestamps threaded
# through the payload/event envelope on every dispatch of the same outbox
# row -- deliberately excluding `runtime_start_ts`/`runtime_complete_ts`
# (wall-clock at dispatch time, always fresh) from the key.
_PANEL_LATENCY_SUMMARY_DEDUP = EventDedupStore()

# Dead-letter reason for a dispatch-time schema violation (KERNEL-08, #2770).
SCHEMA_VIOLATION_REASON = "schema_violation"
INVALID_NOTE_UUID_REASON = "invalid_note_uuid"


@dataclass(frozen=True)
class WorkerHandlers:
    """Feature operations supplied by the process or drain composition."""

    refresh_panel: Callable[..., Any] | None = None
    execute_panel: Callable[..., Any] | None = None
    consume_promotion: Callable[..., Any] | None = None
    synthesize_debrief: Callable[..., Any] | None = None
    process_indexer_event: Callable[..., Any] | None = None
    draft_dead_letter_case: Callable[..., Any] | None = None
    is_schema_violation_reason: Callable[..., bool] | None = None


class MissingWorkerHandler(RuntimeError):
    """A supported topic cannot be dispatched without its configured operation."""


def _require_handler(handlers: WorkerHandlers | None, name: str) -> Callable[..., Any]:
    handler = getattr(handlers, name, None)
    if handler is None:
        raise MissingWorkerHandler(f"outbox worker handler is missing: {name}")
    return handler


class SingletonEffectBlocked(RuntimeError):
    """The row lacks a safe first attempt or another owner already began it."""


def _begin_feature_effect(
    message: Mapping[str, Any], handlers: WorkerHandlers | None
) -> bool:
    topic = message.get("topic")
    if topic not in SINGLETON_EFFECT_TOPICS:
        return False
    # Fail before consuming the attempt for structural or missing-handler errors.
    _validate_dispatch_payload(topic, message.get("payload") or {}, message=message)
    _require_topic_handlers(topic, handlers)
    try:
        admitted = begin_singleton_effect_attempt(str(message["id"]), topic)
    except Exception as exc:
        raise SingletonEffectBlocked("singleton effect guard could not be persisted") from exc
    if not admitted:
        raise SingletonEffectBlocked(
            f"singleton row {message['id']} needs effect reconciliation before dispatch"
        )
    return True

def _index_dispatch_event(payload: Mapping[str, Any], trace_id: str) -> dict[str, Any]:
    return {"event": INDEX_EMBEDDING_REQUESTED, "payload": dict(payload), "trace_id": trace_id}


@dataclass
class _IndexEffectAdmission:
    message: Mapping[str, Any]
    handlers: WorkerHandlers | None
    admitted: bool = False
    after_admission: Callable[[], None] | None = None

    def __bool__(self) -> bool:
        return self.admitted

    def __call__(self) -> None:
        if self.admitted:
            raise SingletonEffectBlocked("index effect was already admitted")
        self.admitted = _begin_feature_effect(self.message, self.handlers)
        if not self.admitted:
            raise SingletonEffectBlocked("index effect could not be admitted")
        if self.after_admission is not None:
            self.after_admission()

    def require(self) -> None:
        if not self.admitted:
            raise MissingWorkerHandler("index handler returned without admitting its effect")


def _index_handlers(
    message: Mapping[str, Any], handlers: WorkerHandlers | None, admission: _IndexEffectAdmission
) -> WorkerHandlers:
    process = _require_handler(handlers, "process_indexer_event")
    assert handlers is not None
    return replace(handlers, process_indexer_event=partial(process, before_effect=admission))


def _dispatch_admission(
    message: Mapping[str, Any], handlers: WorkerHandlers | None
) -> tuple[WorkerHandlers | None, _IndexEffectAdmission | bool]:
    if message.get("topic") == INDEX_EMBEDDING_REQUESTED:
        _validate_dispatch_payload(INDEX_EMBEDDING_REQUESTED, message.get("payload") or {}, message=message)
        admission = _IndexEffectAdmission(message, handlers)
        return _index_handlers(message, handlers, admission), admission
    return handlers, _begin_feature_effect(message, handlers)


def _require_index_admission(guarded: _IndexEffectAdmission | bool) -> None:
    if isinstance(guarded, _IndexEffectAdmission):
        guarded.require()


def _require_topic_handlers(topic: str | None, handlers: WorkerHandlers | None) -> None:
    if topic == PANEL_SCAN_REQUESTED:
        _require_handler(handlers, "refresh_panel")
        _require_handler(handlers, "execute_panel")
    elif topic == INDEX_EMBEDDING_REQUESTED:
        _require_handler(handlers, "process_indexer_event")
    elif topic == PROMOTE_INTENT_CREATED:
        _require_handler(handlers, "consume_promotion")
    elif topic == "debrief.trigger.created":
        _require_handler(handlers, "synthesize_debrief")


class SchemaViolationDispatchError(RuntimeError):
    """A registered-schema payload failed validation at dispatch.

    Raised by :func:`_dispatch_topic` before the real handler runs, so an
    invalid payload never partially processes. Marked so the `run()` consume
    loop dead-letters it immediately with reason ``schema_violation`` instead
    of spending the poison-retry budget (which exists for handler failures on
    otherwise-valid payloads, not for structurally invalid ones) or the
    transient-retry path (a schema violation is never transient).
    """

    def __init__(self, violation: TopicSchemaViolation) -> None:
        super().__init__(str(violation))
        self.violation = violation


class InvalidPanelNoteUUIDDispatchError(ValueError):
    """A stored panel-note UUID is malformed and cannot be dispatched safely.

    This is deliberately distinct from a transient handler error. The source note
    and its queued event are durable evidence, but retrying the same immutable
    malformed UUID only crash-loops the worker. The consume loop dead-letters
    this one row immediately and continues with later events.
    """

    def __init__(self, value: str) -> None:
        super().__init__(f"invalid panel note uuid: {value}")


def _resolve_instance_id() -> str:
    try:
        bundle = get_settings_bundle()
        instance = getattr(bundle, "instance", None)
        if instance is None:
            return _UNKNOWN_INSTANCE
        raw = getattr(instance, "id", None)
        if raw is None:
            return _UNKNOWN_INSTANCE
        resolved = str(raw).strip()
        return resolved if resolved else _UNKNOWN_INSTANCE
    except Exception:
        return _UNKNOWN_INSTANCE


def _configured_event_provenance() -> EventProvenance | None:
    try:
        return EventProvenance.from_instance(get_settings_bundle().instance)
    except Exception:
        return None


_MAX_TRANSIENT_RETRY_ATTEMPTS = 3

# Upper bound on how many times the worker will crash-and-retry a single outbox row
# whose handler raises before that row is dead-lettered (acked + audited) so it can
# no longer block the head of the queue. A row that genuinely needs more than this
# many attempts is treated as poison rather than transient, which prevents the
# `processed_total=0` head-of-line stall observed on dev+prod (#2252).
_MAX_DISPATCH_ATTEMPTS = 5
def _resolve_max_dispatch_attempts() -> int:
    raw = os.getenv("WORKER_MAX_DISPATCH_ATTEMPTS")
    if raw is None:
        return _MAX_DISPATCH_ATTEMPTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _MAX_DISPATCH_ATTEMPTS
    return value if value >= 1 else _MAX_DISPATCH_ATTEMPTS


# Idle backoff (#6811): a tick that handles no outbox row doubles the next sleep,
# up to this cap; the first tick that handles a row resets it to ``interval``. An
# idle worker therefore wakes about once per cap instead of five times a second,
# and a new row waits at most the cap before it is polled.
_DEFAULT_IDLE_MAX_SLEEP_SECONDS = 2.0


def _resolve_idle_max_sleep_seconds(interval: float) -> float:
    raw = os.getenv("WORKER_IDLE_MAX_SLEEP_SECONDS")
    try:
        value = float(raw) if raw is not None else _DEFAULT_IDLE_MAX_SLEEP_SECONDS
    except ValueError:
        value = _DEFAULT_IDLE_MAX_SLEEP_SECONDS
    if value != value or value <= 0:  # NaN or non-positive
        value = _DEFAULT_IDLE_MAX_SLEEP_SECONDS
    return max(value, interval)


def _idle_backoff_sleep(interval: float, idle_ticks: int, idle_max_sleep: float) -> float:
    """Sleep before the next tick: ``interval`` doubled per consecutive idle tick, capped."""

    if interval <= 0 or idle_ticks <= 0:
        return interval
    return min(interval * (2 ** min(idle_ticks, 32)), idle_max_sleep)


class TransientRetryEnqueueError(RuntimeError):
    """Raised when a transient retry cannot be persisted safely."""

    is_transient = True


@dataclass
class WorkerIngestSummary:
    ingested: int


@dataclass
class WorkerPanelSummary:
    emitted: int
    deferred: bool = False


@dataclass
class WorkerTickResult:
    """Outcome of a single worker tick.

    ``state`` is ``"no_vault"`` when no vault is selected and the worker idled
    without touching the filesystem, ``"idle"`` when a vault is bound but the
    outbox had nothing to process, and ``"processed"`` when a message was
    dispatched.
    """

    state: str
    processed: int = 0
    #: MVR-06D: the redacted per-scope outcome of a many-binding tick.
    many_binding: dict[str, Any] | None = None


def _many_binding_supervisor() -> Any:
    """The process supervisor once MVR-06D activated many-binding dispatch, else ``None``.

    Read fresh every tick: the floor commits inside a stopped window, but a running
    pre-activation process must never keep dispatching through the singleton poll.
    """

    from app.instance.background_supervisor import process_background_supervisor
    from app.instance.vault_registry import many_binding_dispatch_enabled

    try:
        supervisor = process_background_supervisor("worker")
    except Exception:
        return None  # the singleton resolver fails closed on the same registry read
    if supervisor is None or not many_binding_dispatch_enabled(supervisor.registry.load()):
        return None
    return supervisor


def _run_many_binding_tick(supervisor: Any) -> WorkerTickResult:
    from app.workers.many_binding_dispatch import process_many_binding_dispatcher

    tick = process_many_binding_dispatcher(supervisor).tick()
    for outcome in tick.outcomes:
        if outcome.lifecycle_status == "failed":
            logger.error(
                "worker binding %s blocked: %s", outcome.scope, outcome.detail or "failed"
            )
    return WorkerTickResult(
        state=tick.state, processed=tick.processed, many_binding=tick.as_dict()
    )


def _resolve_worker_binding_runtime(vault_root: Path | None) -> Any:
    """Scalar env-root binding before the MVR-06B handoff; durable versioned intent after."""

    from app.instance.background_supervisor import process_background_supervisor

    if process_background_supervisor("worker") is None:
        return resolve_scalar_binding_runtime(vault_root=vault_root)
    runtime = resolve_background_worker_runtime(vault_root=vault_root)
    _follow_background_settings(runtime)
    return runtime


def _background_lifecycle_failed() -> bool:
    """A sealed or removed durable member has no root, yet it is failed, not healthy idle."""

    from app.instance.background_supervisor import process_background_supervisor

    try:
        supervisor = process_background_supervisor("worker")
    except Exception:
        return False  # the tick's own resolver fails closed on this registry read
    if supervisor is None:
        return False
    lifecycle = supervisor.reconcile()
    if lifecycle.status != "failed":
        return False
    logger.error("worker tick blocked: background lifecycle is failed: %s", lifecycle.failure)
    return True


_SETTINGS_BINDING: dict[str, str] = {}


def _follow_background_settings(runtime: Any) -> None:
    """Recompile vault-authored settings when this worker's durable binding or root moves.

    The worker rebinds without a restart and settings are process-local, so nothing else
    would stop it dispatching the new vault's notes with the prior vault's routing. An
    ingestion failure degrades loudly on health, exactly like startup ingestion.
    """

    if runtime is None or not getattr(runtime, "background_worker", False):
        return
    # MVR-06C: a relocation keeps the binding but moves its root, so key on both.
    followed = f"{runtime.vault_binding_id}|{runtime.root}"
    if _SETTINGS_BINDING.get("binding") == followed:
        return
    from app.settings.ingestion import ingest_settings

    try:
        ingest_settings(reason="worker_binding_rebind", vault_root=runtime.root)
    except Exception as exc:  # pragma: no cover - defensive; ingest already degrades
        logger.warning("Settings ingestion after worker rebind failed: %s", exc)
    _SETTINGS_BINDING["binding"] = followed


def run_once(
    *,
    vault_root: Path | None = None,
    _eligible_binding_ids: tuple[str, ...] | None = None,
    handlers: WorkerHandlers | None = None,
) -> WorkerTickResult:
    """Run a single worker tick, idling honestly when no vault is selected.

    With no vault bound (``VAULT_ROOT`` unset, no explicit ``vault_root``) the
    worker reports a ``"no_vault"`` state and performs no outbox poll or
    filesystem access, so it never synthesizes a CWD-relative ``./vault`` (#2384).
    A set-but-missing ``VAULT_ROOT`` still raises through the strict resolver,
    preserving the loud misconfiguration contract.
    """
    if _eligible_binding_ids is None and vault_root is None:
        many = _many_binding_supervisor()
        if many is not None:
            # MVR-06D: every binding (and the global scope) dispatches through claims.
            return _run_many_binding_tick(many)
    if _resolve_optional_vault_root(vault_root) is None:
        if _background_lifecycle_failed():
            return WorkerTickResult(state="background_lifecycle_failed", processed=0)
        logger.debug("outbox worker tick idled: no vault selected")
        return WorkerTickResult(state="no_vault", processed=0)

    resolved_root = _resolve_optional_vault_root(vault_root)
    from app.instance.background_supervisor import (
        BackgroundBindingIdle,
        BackgroundLifecycleBlocked,
    )

    try:
        # A transfer drain settles its named source binding, which may already have left
        # durable intent; every ordinary tick resolves the versioned background binding.
        binding_runtime = (
            resolve_scalar_binding_runtime(vault_root=resolved_root)
            if _eligible_binding_ids is not None
            else _resolve_worker_binding_runtime(resolved_root)
        )
    except BackgroundLifecycleBlocked as exc:
        # MVR-06B: a failed lifecycle performs no effect and reconciles on the next tick.
        logger.error("outbox worker tick blocked: %s", exc)
        return WorkerTickResult(state="background_lifecycle_failed", processed=0)
    except BackgroundBindingIdle:
        # MVR-06B: explicit-empty or compatibility no-vault intent is durable idle.
        logger.debug("outbox worker tick idled: durable background intent runs no binding")
        return WorkerTickResult(state="no_vault", processed=0)
    eligible = eligible_worker_bindings(binding_runtime)
    if _eligible_binding_ids is not None:
        if eligible is None or not set(_eligible_binding_ids).issubset(eligible):
            raise RuntimeError("transfer drain cannot widen worker bindings")
        eligible = _eligible_binding_ids
    binding_stamp = required_worker_binding_stamp(binding_runtime)
    message = (
        poll_outbox_one()
        if eligible is None
        else poll_outbox_one(
            eligible_binding_ids=eligible,
            required_binding_stamp=binding_stamp,
        )
    )
    if not message:
        if binding_stamp is not None and count_deferred_outbox_rows(
            required_binding_stamp=binding_stamp
        ):
            return WorkerTickResult(state="blocked_pending_mvr06", processed=0)
        return WorkerTickResult(state="idle", processed=0)

    topic = message.get("topic")
    payload = message.get("payload") or {}
    trace_id = (
        payload.get("trace_id")
        or message.get("trace_id")
        or _trace_id_from_envelope(message.get("event"))
        or "-"
    )
    event_id = _event_id_from_message(message)
    with worker_effect_window(message, runtime=binding_runtime):
        guarded: _IndexEffectAdmission | bool = False
        try:
            dispatch_handlers, guarded = _dispatch_admission(message, handlers)
            _dispatch_topic(
                topic, payload, trace_id=trace_id, message=message,
                event_id=event_id, vault_root=resolved_root, handlers=dispatch_handlers,
            )
            _require_index_admission(guarded)
        except SingletonEffectBlocked as exc:
            logger.error("%s", exc)
            return WorkerTickResult(state="singleton_reconciliation_required", processed=0)
        except InvalidPanelNoteUUIDDispatchError as uuid_exc:
            # This exception is raised by the worker's UUID check before
            # either Panel operation is invoked.
            logger.warning(
                "worker dead-lettered malformed panel note uuid topic=%s id=%s",
                topic,
                message.get("id"),
            )
            _dead_letter_and_ack(
                message["id"],
                topic=topic,
                payload=payload,
                reason=INVALID_NOTE_UUID_REASON,
                attempts=0,
                trace_id=None if trace_id == "-" else trace_id,
                error=str(uuid_exc),
                source_vault_binding_id=str(
                    message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                ),
            )
            return WorkerTickResult(state="processed", processed=1)
        except SchemaViolationDispatchError as schema_exc:
            if guarded:
                raise
            # Immediate dead-letter (KERNEL-08, #2770): see the matching branch in
            # run()'s consume loop for the invariant (never transient, no retry budget).
            logger.warning(
                "worker dead-lettered schema violation topic=%s id=%s reason=%s",
                topic,
                message.get("id"),
                schema_exc.violation.reason,
            )
            _dead_letter_and_ack(
                message["id"],
                topic=topic,
                payload=payload,
                reason=SCHEMA_VIOLATION_REASON,
                handlers=handlers,
                attempts=0,
                trace_id=None if trace_id == "-" else trace_id,
                error=str(schema_exc),
                source_vault_binding_id=str(
                    message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                ),
            )
            return WorkerTickResult(state="processed", processed=1)
        except Exception as exc:
            if guarded or classify_dispatch_failure(exc) is not DispatchFailure.INDETERMINATE:
                raise
            if isinstance(guarded, _IndexEffectAdmission):
                guarded()
            _dead_letter_and_ack(
                message["id"], topic=topic, payload=payload,
                reason="dispatch_indeterminate", attempts=0,
                trace_id=None if trace_id == "-" else trace_id, error=str(exc),
                source_vault_binding_id=str(
                    message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                ),
            )
            return WorkerTickResult(state="processed", processed=1)
        acknowledged = ack_outbox(message["id"])
        if guarded and not acknowledged:
            raise SingletonEffectBlocked("singleton effect acknowledgement was not recorded")
    return WorkerTickResult(state="processed", processed=1)


class OutboxDrainBlocked(RuntimeError):
    """MVR-06D: the binding holds claim/quarantine state the singleton drain must not touch."""


def _require_drainable_under_claims(runtime: Any, binding_id: str) -> None:
    """After the MVR-06D floor, refuse a singleton drain over claim/quarantine state.

    The reactivation/transfer drain runs while the binding is sealed or exclusively
    drained, so no many-binding worker can claim its rows concurrently; but its poll and
    ack know nothing of claims. A quarantined, effect-bearing, reconciliation-required,
    or live-claimed row is therefore never dispatched or acknowledged here.
    """

    from app.instance.vault_registry import many_binding_dispatch_enabled
    from app.outbox.durable import _open_conn
    from app.outbox.claims import drain_blockers, require_claim_schema
    from app.outbox.durable import queue_configured

    if not many_binding_dispatch_enabled(runtime.registry_store.load()):
        return
    if not queue_configured():
        return  # no durable queue exists, so no claim state can exist either
    conn = _open_conn()
    try:
        require_claim_schema(conn)
        blockers = drain_blockers(conn, binding_id)
    finally:
        conn.close()
    if any(blockers.values()):
        raise OutboxDrainBlocked(
            "the binding's queue holds claim or quarantine state "
            f"({', '.join(f'{k}={v}' for k, v in blockers.items() if v)}); resolve it through "
            "the claim protocol or governed quarantine before draining"
        )


SINGLETON_DRAIN_CONTRACT = "agentic-pkm.mvr06d-singleton-drain.v1"
_DRAIN_CLAIM_WAITS = 50
_DRAIN_CLAIM_WAIT_SECONDS = 0.2


def _drain_index_effect(
    conn: Any,
    claim: OutboxClaim,
    message: Mapping[str, Any],
    payload: Mapping[str, Any],
    trace_id: str,
    vault_root: Path,
    handlers: WorkerHandlers | None,
    context: Mapping[str, Any],
) -> str:
    from app.outbox import claims
    from app.outbox.durable import open_outbox_txn_conn

    txn = None
    admission = _IndexEffectAdmission(message, handlers)
    try:
        with ExitStack() as effects:
            def enter_effect() -> None:
                nonlocal claim, txn
                claim = claims.mark_effect_pending(conn, claim, {
                    "contract": SINGLETON_DRAIN_CONTRACT, "kind": "singleton_drain",
                    "topic": claim.topic, "vault_binding_id": claim.vault_binding_id,
                    "claim_token": claim.token, "consumer_context": context,
                })
                txn = open_outbox_txn_conn()
                if txn is None:
                    raise RuntimeError("the claim-aware drain requires a transactional DB connection")
                effects.enter_context(claims.fenced_effect(
                    txn, claim, outcome=claims.OUTCOME_APPLIED,
                    receipt={"consumer_context": context, "claim_token": claim.token},
                ))

            admission.after_admission = enter_effect
            dispatch_handlers = _index_handlers(message, handlers, admission)
            _dispatch_topic(claim.topic, payload, trace_id=trace_id, message=message,
                            event_id=_event_id_from_message(message), vault_root=vault_root,
                            handlers=dispatch_handlers)
            admission.require()
    except Exception:
        if admission.admitted:
            claims.mark_reconciliation_required(conn, claim, reason="drain effect outcome is neither durable nor provably absent")
        else:
            claims.release_claim(conn, claim, failed=False)
        raise
    finally:
        if txn is not None:
            txn.close()
    claims.ack_claim(conn, claim, consumer_context=context)
    return "processed"


def _drain_one_under_claims(
    runtime: Any, binding_id: str, eligible: tuple[str, ...], *, vault_root: Path,
    handlers: WorkerHandlers | None,
) -> str:
    """MVR-06D: settle one source row of a transfer/reactivation drain through a claim.

    After the floor the drain may run while many-binding workers are live, so every row is
    leased through the same recoverable claim protocol (one owner per row, token-fenced
    effect, acknowledgement only with a durable outcome). Quarantined and
    reconciliation-required rows are never claimable here, so they stay pending and the
    drain reports them unsettled. The drain keeps the singleton handler set; a crash
    inside a non-atomic handler leaves an unprovable ``effect_pending`` that blocks.
    """

    from app.outbox import claims
    from app.outbox.durable import _open_conn, open_outbox_txn_conn
    from app.workers.many_binding_dispatch import _lease_seconds

    owner = f"singleton-drain:{binding_id}"
    conn = _open_conn()
    try:
        claim = None
        for scope in eligible:
            if scope == COMPATIBILITY_BINDING_ID:
                continue  # activation proved no unscoped row is pending
            claim = claims.claim_next(
                conn, owner=owner, vault_binding_id=scope, lease_seconds=_lease_seconds()
            )
            if claim is not None:
                break
        if claim is None:
            return "idle"
        context = {"owner": owner, "routing_class": "drain"}
        if claim.recovered_effect_pending:
            if claim.effect_outcome is not None:
                claims.ack_claim(conn, claim, consumer_context={**context, "reconciled": "effect_outcome_durable"})
                return "processed"
            claims.mark_reconciliation_required(
                conn, claim, reason="a drained effect outcome is neither durable nor provably absent"
            )
            raise OutboxDrainBlocked("a source row needs effect reconciliation before draining")
        message = claim.message()
        try:
            _require_topic_handlers(claim.topic, handlers)
        except MissingWorkerHandler:
            # No feature effect was admitted. Counting this configuration
            # refusal would consume the durable singleton guard and prevent
            # a safe first attempt after the handler is restored.
            claims.release_claim(conn, claim, failed=False)
            raise
        with worker_effect_window(message, runtime=runtime):
            payload = claim.payload
            trace_id = payload.get("trace_id") or _trace_id_from_envelope(claim.event) or "-"
            if claim.topic == INDEX_EMBEDDING_REQUESTED:
                return _drain_index_effect(conn, claim, message, payload, trace_id, vault_root, handlers, context)
            try:
                _begin_feature_effect(message, handlers)
            except Exception:
                claims.release_claim(conn, claim, failed=False)
                raise
            claim = claims.mark_effect_pending(
                conn,
                claim,
                {
                    "contract": SINGLETON_DRAIN_CONTRACT,
                    "kind": "singleton_drain",
                    "topic": claim.topic,
                    "vault_binding_id": claim.vault_binding_id,
                    "claim_token": claim.token,
                    "consumer_context": context,
                },
            )
            txn = open_outbox_txn_conn()
            if txn is None:
                claims.release_claim(conn, claim, failed=False)
                raise RuntimeError("the claim-aware drain requires a transactional DB connection")
            try:
                with claims.fenced_effect(
                    txn, claim, outcome=claims.OUTCOME_APPLIED,
                    receipt={"consumer_context": context, "claim_token": claim.token},
                ) as effect_conn:
                    if claim.topic in STORE_ATOMIC_DISPATCH_TOPICS:
                        dispatch_store_atomic_effect(
                            claim.topic, payload, conn=effect_conn, trace_id=trace_id,
                            source_vault_binding_id=claim.vault_binding_id, message=message,
                        )
                    else:
                        _dispatch_topic(
                            claim.topic, payload, trace_id=trace_id, message=message,
                            event_id=_event_id_from_message(message), vault_root=vault_root,
                            handlers=handlers,
                        )
            except (InvalidPanelNoteUUIDDispatchError, SchemaViolationDispatchError) as exc:
                # UUID/schema refusal occurs before any feature effect.
                claims.quarantine_claim(conn, claim, reason="drain_dispatch_refused")
                logger.warning("drain quarantined row %s: %s", claim.row_id, exc)
                return "processed"
            except (claims.StaleClaimToken, claims.EffectAlreadyRecorded):
                return "stale_claim_rejected"  # another owner holds or settled this row
            except Exception:
                if claim.topic in STORE_ATOMIC_DISPATCH_TOPICS:
                    claims.release_claim(conn, claim, failed=True)
                else:
                    # A rolled back store transaction cannot prove a file or external
                    # effect absent. Keep the row blocked until its outcome is reconciled.
                    claims.mark_reconciliation_required(
                        conn, claim, reason="drain effect outcome is neither durable nor provably absent"
                    )
                raise
            finally:
                txn.close()
            claims.ack_claim(conn, claim, consumer_context=context)
            return "processed"
    finally:
        conn.close()


def drain_binding_outbox(
    *, vault_root: Path, binding_id: str, include_compatibility: bool = False,
    handlers: WorkerHandlers | None = None,
) -> dict[str, Any]:
    """Settle source work through real dispatch/receipt/ack under its original ID."""
    from app.instance.settings_rebind import SettingsRebindStore
    from app.outbox.durable import pending_transfer_rows
    runtime = resolve_scalar_binding_runtime(requested_binding_id=binding_id, vault_root=vault_root)
    if runtime is None or runtime.vault_binding_id != binding_id:
        raise RuntimeError("transfer drain requires the source binding runtime")
    _require_drainable_under_claims(runtime, binding_id)
    rebind = runtime.registry_store.load().settings_rebind
    compatibility = include_compatibility or (rebind is not None and SettingsRebindStore(runtime.registry_store).read().candidate_binding_id == binding_id)
    eligible = (binding_id, COMPATIBILITY_BINDING_ID) if compatibility else (binding_id,)
    from app.instance.vault_registry import many_binding_dispatch_enabled
    from app.outbox.durable import queue_configured

    claim_aware = queue_configured() and many_binding_dispatch_enabled(runtime.registry_store.load())
    settled: list[str] = []
    waits = 0
    for _ in range(10000):
        pending = pending_transfer_rows(binding_id, include_compatibility=compatibility)
        if not pending:
            return {"schema": "binding-transfer-drain.v1", "source_binding_id": binding_id,
                    "terminal_row_ids": settled, "unsettled": 0}
        if claim_aware:
            state = _drain_one_under_claims(
                runtime, binding_id, eligible, vault_root=vault_root, handlers=handlers
            )
            if state == "idle" and waits < _DRAIN_CLAIM_WAITS:
                # A live many-binding claim owns the remaining row: let it settle.
                waits += 1
                time.sleep(_DRAIN_CLAIM_WAIT_SECONDS)
                continue
        else:
            state = run_once(vault_root=vault_root, _eligible_binding_ids=eligible, handlers=handlers).state
        remaining = pending_transfer_rows(binding_id, include_compatibility=compatibility)
        previous_ids = {str(row["id"]) for row in pending}
        remaining_ids = {str(row["id"]) for row in remaining}
        settled.extend(sorted(previous_ids - remaining_ids))
        if state != "processed" or remaining_ids == previous_ids:
            raise RuntimeError("source queue has unsettled or stale rows; transfer is not ready")
    raise RuntimeError("source queue drain exceeded its bounded budget")


def _message_meta(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    envelope = message.get("event")
    meta = getattr(envelope, "meta", None)
    return meta if isinstance(meta, Mapping) else None


def _validate_dispatch_payload(
    topic: str | None, payload: Mapping[str, Any], *, message: Mapping[str, Any]
) -> str | None:
    """Validate ``payload`` at dispatch against its registered topic schema.

    Grandfathering (cross-task invariant #1, ``docs/RUNTIME_CORRECTNESS_KERNEL/README.md``):
    a row with no ``meta.payload_schema``/``meta.schema_version`` tag predates
    the registry ("v0") and is validated log-only — a violation is logged, never
    dead-lettered. A row carrying the tag is hard-validated: a violation raises
    :class:`SchemaViolationDispatchError` so the caller dead-letters immediately
    with reason ``schema_violation`` instead of running the handler on a payload
    known to violate its own contract (no partial processing).

    Version semantics (#5704): a tagged row is validated against the exact
    registered version it was written under (``<topic>.v1`` rows keep the open
    v1 contract, ``<topic>.v2`` rows the closed one); a v0 row is checked
    log-only against the v1 baseline. Returns the row's schema ref
    (:func:`dispatch_schema_ref`) so a worker retry re-emits under the same
    version, or ``None`` for an unregistered topic.

    The contract covers what the producer stored. ``run()`` adds the envelope's
    ``event_id`` to the payload for its handlers; a closed schema that does not
    declare it must not refuse the row for that (#7200).
    """
    if topic is None or not is_registered_topic(topic):
        return None
    stored = message.get("payload")
    if isinstance(stored, Mapping) and "event_id" in payload and "event_id" not in stored:
        payload = {key: value for key, value in payload.items() if key != "event_id"}
    version = resolve_payload_schema_version(_message_meta(message))
    schema_ref = dispatch_schema_ref(topic, version)
    try:
        validate_topic_payload(
            topic,
            payload,
            schema_ref=baseline_schema_ref(topic) if schema_ref == LEGACY_UNTAGGED_V0 else schema_ref,
        )
    except TopicSchemaViolation as violation:
        if version.is_grandfathered:
            logger.warning(
                "worker schema violation on grandfathered (pre-registry) row topic=%s reason=%s",
                topic,
                violation.reason,
            )
            return schema_ref
        raise SchemaViolationDispatchError(violation) from violation
    return schema_ref


def _dispatch_topic(
    topic: str | None,
    payload: Mapping[str, Any],
    *,
    trace_id: str,
    message: Mapping[str, Any],
    event_id: str = "",
    vault_root: Path | None = None,
    handlers: WorkerHandlers | None = None,
) -> None:
    """Dispatch one outbox message to its real topic handler.

    This is the single shared dispatch table used by both ``run_once`` and the
    production daemon ``run()`` loop. Keeping one table prevents the two paths
    from diverging, which is how a supported topic (e.g. ``promote.intent.created``
    or ``index.embedding.requested``) could be acked as "unsupported" via
    ``run_once`` while ``run()`` actually handled it (#2407).

    Schema validation (KERNEL-08, #2770) runs first, before any handler: an
    invalid payload against a registered schema must never partially process.
    """
    payload_schema = _validate_dispatch_payload(topic, payload, message=message)
    _require_topic_handlers(topic, handlers)
    source_vault_binding_id = str(
        message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
    )
    if topic == INGEST_OBJECT_CREATED:
        if _is_companion_source_event(payload, vault_root=vault_root):
            logger.info("object-created ingest skipped: companion continuity file")
            return
        handle_ingest_object_created(
            _indexer_payload(payload), vault_root=_resolve_optional_vault_root(vault_root)
        )
    elif topic == INGEST_VAULT_CHANGED:
        handle_ingest_vault_changed(
            payload,
            vault_root=vault_root,
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
            payload_schema=payload_schema,
        )
    elif topic == INGEST_OBJECT_DELETED:
        handle_ingest_object_deleted(payload, vault_root=vault_root)
    elif topic == PANEL_SCAN_REQUESTED:
        event_timestamp = message.get("timestamp") or payload.get("timestamp")
        handle_panel_scan_requested(
            payload,
            vault_root=vault_root,
            trace_id=trace_id,
            scan_requested_ts=event_timestamp,
            source_vault_binding_id=source_vault_binding_id,
            payload_schema=payload_schema,
            handlers=handlers,
        )
    elif topic == PROMOTE_INTENT_CREATED:
        consume_promotion = _require_handler(handlers, "consume_promotion")
        consume_promotion(
            payload,
            trace_id=trace_id,
            event_id=event_id,
        )
    elif topic == "debrief.trigger.created":
        synthesize = _require_handler(handlers, "synthesize_debrief")
        synthesize(
            payload, vault_root=_resolve_optional_vault_root(vault_root),
            vault_binding_id=source_vault_binding_id,
        )
    elif topic == NOTE_MOVE_WORKBENCH:
        handle_note_move_workbench(payload, trace_id=trace_id)
    elif topic == INDEX_EMBEDDING_REQUESTED:
        _require_handler(handlers, "process_indexer_event")(_index_dispatch_event(payload, trace_id))
    elif topic == KNOWLEDGE_ACQUISITION_STAGE_COMPLETED:
        handle_knowledge_acquisition_stage_completed(
            payload,
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
        )
    elif topic == KNOWLEDGE_ACQUISITION_STAGE_DEAD_LETTERED:
        handle_knowledge_acquisition_stage_dead_lettered(
            payload,
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
        )
    else:
        logger.debug("worker skipping unsupported topic=%s trace_id=%s", topic, trace_id)


def dispatch_store_atomic_effect(
    topic: str,
    payload: Mapping[str, Any],
    *,
    conn: Any,
    trace_id: str | None,
    source_vault_binding_id: str,
    message: Mapping[str, Any],
) -> None:
    """MVR-06D: run one admitted store-atomic handler inside the fenced effect transaction."""

    if topic not in STORE_ATOMIC_DISPATCH_TOPICS:
        raise ValueError(f"topic {topic!r} has no store-atomic effect contract")
    _validate_dispatch_payload(topic, payload, message=message)
    handler = (
        handle_knowledge_acquisition_stage_completed
        if topic == KNOWLEDGE_ACQUISITION_STAGE_COMPLETED
        else handle_knowledge_acquisition_stage_dead_lettered
    )
    handler(
        payload,
        trace_id=trace_id,
        source_vault_binding_id=source_vault_binding_id,
        conn=conn,
    )


def _indexer_payload(payload: Mapping[str, Any]) -> dict[str, object]:
    return dict(payload)


def _is_companion_source_event(payload: Mapping[str, Any], *, vault_root: Path | None = None) -> bool:
    resolved_root = _resolve_optional_vault_root(vault_root)
    return any(
        is_companion_path(Path(str(payload[key])), resolved_root)
        for key in ("path", "relative_path", "vault_path", "source_ref")
        if payload.get(key)
    )


def _trace_id_from_envelope(envelope: object) -> str | None:
    if isinstance(envelope, dict):
        raw = envelope.get("trace_id")
        return str(raw) if raw else None
    raw = getattr(envelope, "trace_id", None)
    return str(raw) if raw else None


def handle_ingest_object_deleted(payload: Mapping[str, Any], *, vault_root: Path | None = None) -> None:
    """Purge the deleted object's vectors from the durable index (T-delete).

    The purge itself is delegated to
    ``app.services.indexer.purge_object_vectors`` -- the established indexer
    seam onto the vector index (this worker must not import the transitional
    ``app.stores`` layer directly; ``tests/architecture/
    test_deprecated_store_callers.py`` forbids new callers). This handler
    owns only the event-side contract: payload parsing, logging, and
    never-crash degradation.

    D-2 tombstone semantics are preserved: only ``store_vector_index`` rows
    are removed (all views for the object, since neither store backend's
    ``purge_vectors`` filters by view -- see ``app/stores/memory.py``/
    ``app/stores/pg.py``); the ``store_objects`` row is never touched and
    stays as a ``path=NULL`` tombstone per
    ``tests/properties/test_tombstone_lineage.py`` (D-2, pinned by PR #2943).

    Idempotent under at-least-once redelivery: purging an object with no
    vector rows (already purged by a prior delivery, or never indexed) is a
    documented no-op on both store backends (``purge_vectors`` returns 0
    instead of raising) -- see KERNEL-11's harness registration for this
    topic in ``tests/workers/test_handler_idempotency_harness.py``.

    In-process cache coherence for the retrieval hybrid store
    (``app/retrieval/hybrid.py``) is handled by the existing rebuild seam,
    not here: per KERNEL-05 (``docs/RUNTIME_CORRECTNESS_KERNEL/
    RETRIEVAL_READS_DURABLE_INDEX.md``), the in-process cache is a
    cache-through of the durable index rebuilt via
    ``rebuild_from_durable_index()`` at process warm / explicit rebuild and
    kept fresh by the serving path's generation check (G1res-1, #2981:
    ``_revalidate_cache_generation()`` compares the durable store-generation
    token at most once per min-check interval and rebuilds on mismatch), the
    same seam ``handle_ingest_object_created`` and the indexer consumer rely
    on for their own purge+upsert writes -- this handler does not need its
    own bespoke cache-eviction path to stay consistent with that contract.
    """
    if _is_companion_source_event(payload, vault_root=vault_root):
        logger.info("ingest delete skipped: companion continuity file")
        return
    raw_uuid = resolve_event_object_id(dict(payload))
    object_id: UUID | None = None
    if raw_uuid:
        try:
            object_id = UUID(str(raw_uuid))
        except (ValueError, AttributeError, TypeError):
            object_id = None

    purged = 0
    if object_id is not None:
        purged = purge_object_vectors(object_id)
    else:
        logger.warning(
            "ingest delete event missing a resolvable uuid; skipping vector purge path=%s",
            payload.get("path"),
        )

    logger.info(
        "handled ingest delete event uuid=%s path=%s deleted=%s purged_vectors=%s",
        payload.get("uuid"),
        payload.get("path"),
        payload.get("deleted"),
        purged,
    )


# KA stage-scope this candidate's terminal artifact is written at (`REFINEMENT_
# PIPELINE_CONTRACT.md` § Stage execution model): `stage.completed` events fire
# for `normalize` and every extractor run too, but only a `candidate`-stage
# completion means a candidate note now exists and is eligible to advance
# toward triage. Intermediate stages are traced (dispatched, logged) but their
# bounded downstream action is a deliberate no-op -- there is no candidate yet
# to mark ready.
_KA_CANDIDATE_STAGE = "candidate"


def _ka_stage_scope(payload: Mapping[str, Any]) -> str:
    """The same identity segment KA-06's producer folds into its idempotency key.

    Mirrors ``app.knowledge_acquisition.stage_events._stage_scope``: an
    extractor run is scoped by ``{stage}:{extractor_id}``, a bare stage
    (``normalize``, ``candidate``) by the stage name alone. Recomputing it here
    (rather than importing the KA-layer private helper) keeps this worker-side
    consumer decoupled from the KA producer module's internals while deriving
    an identical scope string from the same payload fields the producer put on
    the wire.
    """
    stage = str(payload.get("stage") or "")
    extractor_id = payload.get("extractor_id")
    return f"{stage}:{extractor_id}" if extractor_id else stage


def _emit_ka_consumer_signal(
    event_type: str,
    *,
    content_identity: str,
    fingerprint: str,
    payload: Mapping[str, Any],
    trace_id: str | None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    conn: Any = None,
) -> None:
    """Durable, item-scoped observability signal for a handled KA stage event.

    MVR-06D: with ``conn`` (the many-binding worker's fenced effect transaction) the DB
    outbox row is the whole durable effect and commits atomically with the claim's
    effect outcome; the JSONL audit fallback sink and the in-process fast-path are
    skipped, so a rolled-back or stale-token effect leaves no trace and a reconciled
    redelivery never re-emits.

    Mirrors ``_dead_letter_outbox_message``'s dual-write shape (JSONL audit
    sink always; DB outbox additionally when enabled) rather than an
    in-process cache: KERNEL-02/11 treat an in-memory dedup set as a fast-path
    only, never the idempotency source of truth (it is lost on restart). The
    idempotency key is derived through the single shared KERNEL-02 helper
    (``derive_idempotency_key``) from the SAME ``(topic, content_identity,
    stage-scope:stage_version)`` fingerprint the KA-06 producer already used
    to key its own emission -- so redelivery of the identical producer event
    reproduces the identical consumer-signal key and dedups to one row via
    ``ON CONFLICT (id) DO NOTHING``, without this worker needing its own
    ad-hoc scheme or a volatile cache.
    """
    key = derive_idempotency_key(event_type, content_identity, fingerprint)
    if conn is None and _KA_CONSUMER_SIGNAL_DEDUP.seen(key):
        logger.debug(
            "KA consumer signal skipped (duplicate delivery) event_type=%s content_identity=%s",
            event_type,
            content_identity,
        )
        return

    event = make_outbox_event(
        event_type,
        source="worker",
        trace_id=trace_id,
        payload=dict(payload),
        event_provenance=_configured_event_provenance(),
    )
    try:
        if conn is None:
            append_jsonl_outbox_event(_outbox_audit_path(), event, default_source="worker")
            if not _use_db_outbox():
                return
        write_outbox_event(
            event,
            conn,
            idempotency_key=key,
            vault_binding_id=source_vault_binding_id,
            producer="worker.ka_consumer_signal",
        )
    except Exception:
        if conn is not None:
            # Fenced store effect: a failure propagates and rolls the transaction back.
            raise
        # Best-effort observability signal: a failure here must never re-block
        # the outbox poll loop or fail the dispatch of the KA stage event
        # itself (these are audit-only side effects).
        logger.exception(
            "worker failed to record KA consumer signal event_type=%s content_identity=%s",
            event_type,
            content_identity,
        )


def handle_knowledge_acquisition_stage_completed(
    payload: Mapping[str, Any],
    *,
    trace_id: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    conn: Any = None,
) -> None:
    """Consume ``knowledge_acquisition.stage.completed`` (KA-06 → KA-07, #3107).

    Bounded, minimal downstream action -- NOT the triage engine
    (`INGESTION_AND_TRIAGE_POLICY.md`/`CONTEXTUALIZATION_LAYER` own that,
    docs-only target state; out of scope here per the Issue). Only the
    ``candidate`` stage (the pipeline's terminal stage, where a candidate note
    now exists per `CANDIDATE_WRITEBACK.md`) has a concrete action: emit a
    durable, item-scoped ``knowledge_acquisition.candidate.ready_for_triage``
    observability signal marking the candidate eligible for triage pickup.
    Every other stage (`normalize`, each extractor run) is a traced no-op --
    dispatched and logged, no signal emitted -- because there is no candidate
    yet to mark ready.

    Idempotent: the emitted signal's key is derived from the same
    ``(content_identity, stage-scope, stage_version)`` fingerprint the
    producer used, so redelivery of the same stage-completed event converges
    on the durable DB-outbox row (when enabled) via ``ON CONFLICT DO NOTHING``
    -- no duplicate signal for a duplicate delivery.
    """
    stage = str(payload.get("stage") or "")
    content_identity = payload.get("content_identity")
    if not isinstance(content_identity, str) or not content_identity:
        logger.warning(
            "knowledge_acquisition.stage.completed missing content_identity; skipping stage=%s",
            stage,
        )
        return

    if stage != _KA_CANDIDATE_STAGE:
        logger.debug(
            "knowledge_acquisition.stage.completed traced, no downstream action "
            "(non-terminal stage) stage=%s content_identity=%s trace_id=%s",
            stage,
            content_identity,
            trace_id,
        )
        return

    stage_version = payload.get("stage_version")
    fingerprint = f"{_ka_stage_scope(payload)}:{stage_version}"
    _emit_ka_consumer_signal(
        KA_CANDIDATE_READY_FOR_TRIAGE,
        content_identity=content_identity,
        fingerprint=fingerprint,
        payload={
            "content_identity": content_identity,
            "stage": stage,
            "stage_version": stage_version,
            "artifact_path": payload.get("artifact_path"),
        },
        trace_id=trace_id,
        source_vault_binding_id=source_vault_binding_id,
        conn=conn,
    )
    logger.info(
        "knowledge_acquisition candidate ready for triage content_identity=%s trace_id=%s",
        content_identity,
        trace_id,
    )


def handle_knowledge_acquisition_stage_dead_lettered(
    payload: Mapping[str, Any],
    *,
    trace_id: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    conn: Any = None,
) -> None:
    """Consume ``knowledge_acquisition.stage.dead_lettered`` (KA-06 → KA-07, #3107).

    Item-scoped surfacing only: this handler never raises, so a dead-lettered
    stage failure for one item never blocks dispatch of sibling items' events
    (`REFINEMENT_PIPELINE_CONTRACT.md` § Stage execution model: "loud and
    item-scoped ... without blocking other items or other extractors" --
    the same invariant KA-06's producer upholds at emission time; this
    consumer preserves it at dispatch time too). Surfaces a durable,
    observable ``knowledge_acquisition.stage.dead_letter_surfaced`` signal
    (JSONL audit sink + DB outbox when enabled) distinct from the worker's own
    dispatch-poison signal (``OUTBOX_EVENT_DEAD_LETTERED``) -- this is a KA
    stage COMPUTE failure the producer already recorded, never a queued
    outbox row exhausting dispatch attempts.

    Idempotent by the same content-derived key scheme as the completed-event
    handler above: redelivery of the same dead-letter event reproduces the
    same key and dedups.
    """
    stage = str(payload.get("stage") or "")
    content_identity = payload.get("content_identity")
    if not isinstance(content_identity, str) or not content_identity:
        logger.warning(
            "knowledge_acquisition.stage.dead_lettered missing content_identity; "
            "surfacing degraded, stage=%s",
            stage,
        )
        content_identity = ""

    stage_version = payload.get("stage_version")
    fingerprint = f"{_ka_stage_scope(payload)}:{stage_version}:dead_letter_surfaced"
    _emit_ka_consumer_signal(
        KA_STAGE_DEAD_LETTER_SURFACED,
        content_identity=content_identity or "unknown",
        fingerprint=fingerprint,
        payload={
            "content_identity": content_identity,
            "stage": stage,
            "stage_version": stage_version,
            "extractor_id": payload.get("extractor_id"),
            "reason": payload.get("reason"),
            "error": payload.get("error"),
        },
        trace_id=trace_id,
        source_vault_binding_id=source_vault_binding_id,
        conn=conn,
    )
    logger.warning(
        "knowledge_acquisition stage dead-letter surfaced content_identity=%s stage=%s "
        "reason=%s trace_id=%s",
        content_identity,
        stage,
        payload.get("reason"),
        trace_id,
    )


def _ensure_logging_configured() -> None:
    """Install the shared process-level JSON formatter (structured logging #3895).

    Root-logger wiring via ``configure_json_logging`` keeps every
    ``logging.getLogger(__name__)`` call site untouched and renders each
    worker log line as one JSON object on stdout with the span-schema field
    conventions (trace_id, status, extra) from
    ``docs/OBSERVABILITY.md :: JSON log and span schema``. Re-invocation
    rebinds the handler to the current stdout so pytest's capsys-replaced
    streams stay aligned (same contract the previous local stderr setup had).
    """
    configure_json_logging()
    # Records must reach the root JSON handler; the pre-#3895 local handler
    # setup switched this off.
    logger.propagate = True


def _resolve_optional_vault_root(vault_root: Path | None = None) -> Path | None:
    """Resolve the worker's vault root, or ``None`` when no vault is selected.

    Precedence: explicit ``vault_root`` -> existing ``WATCHER_VAULT_PATH`` ->
    existing ``VAULT_ROOT`` -> existing legacy ``/app/vault`` mount. The legacy
    ``/app/vault`` mount check is intentionally kept here; its removal is Slice
    05D (#2386) and out of scope for this slice. The silent CWD-relative
    ``Path("vault")`` fallback is removed (#2384): with no vault selected this
    returns ``None`` so the worker idles instead of synthesizing ``./vault``.
    """
    if vault_root is not None:
        return vault_root.expanduser().resolve()
    # MVR-06B: after the bridge handoff durable versioned intent owns the worker's
    # binding; the env root is a pre-handoff bootstrap adapter only, so a rebind needs no
    # restart and empty intent idles even with an env root configured.
    from app.instance.background_supervisor import durable_background_root

    durable, durable_root = durable_background_root()
    if durable:
        return None if durable_root is None else durable_root.resolve()
    watcher_root = os.getenv("WATCHER_VAULT_PATH")
    if watcher_root:
        watcher_path = Path(watcher_root).expanduser()
        if watcher_path.exists():
            return watcher_path.resolve()
    env_root = os.getenv("VAULT_ROOT")
    if env_root:
        env_path = Path(env_root).expanduser()
        if env_path.exists():
            return env_path.resolve()
    mounted_root = Path("/app/vault")  # legacy mount, removed in slice 05D (#2386)
    if mounted_root.exists():
        return mounted_root.resolve()
    return None


def _resolve_vault_root(vault_root: Path | None = None) -> Path:
    """Resolve the worker vault root, raising when no vault is selected.

    Event handlers require a vault root to locate note files; they call this
    strict variant. The no-vault idle decision is made earlier (see
    :func:`run_once`) so handlers are only reached once a vault is bound.
    """
    resolved = _resolve_optional_vault_root(vault_root)
    if resolved is None:
        raise NoVaultSelectedError(
            "outbox worker requires a selected vault to process events; "
            "VAULT_ROOT is unset"
        )
    return resolved


def _note_path_from_payload(payload: Mapping[str, Any], *, vault_root: Path) -> Path:
    rel_value = payload.get("relative_path")
    raw = payload.get("vault_path")

    if raw:
        candidate = Path(str(raw)).expanduser()
        try:
            resolved_candidate = candidate.resolve()
            resolved_root = vault_root.resolve()
            resolved_candidate.relative_to(resolved_root)
            return resolved_candidate
        except Exception:
            pass

    if not rel_value:
        raise ValueError("missing relative_path in ingest payload")

    note_path = vault_root / Path(str(rel_value))
    return note_path.expanduser().resolve()


def _assert_profile_ingestible(
    note_path: Path,
    *,
    vault_root: Path,
    note_uuid: str | None,
    source_text: str | None = None,
) -> None:
    resolved_root = vault_root.expanduser().resolve(strict=True)
    resolved_note_path = note_path.expanduser().resolve(strict=True)
    assert_profile_note_ingestible(
        resolved_root,
        resolved_note_path.relative_to(resolved_root).as_posix(),
        _normalize_uuid_value(note_uuid),
        source_text=source_text,
    )


def _normalize_uuid_value(raw: str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple)):
        if not raw:
            return ""
        return _normalize_uuid_value(raw[0])
    value = str(raw).strip()
    if value.startswith("[[") and value.endswith("]]"):
        value = value[2:-2].strip()
    return value


def _event_id_from_message(message: Mapping[str, Any]) -> str:
    evt = message.get("event")
    if hasattr(evt, "event_id"):
        return str(getattr(evt, "event_id") or "")
    payload = message.get("payload")
    if isinstance(payload, Mapping):
        event_id = payload.get("event_id")
        if event_id:
            return str(event_id)
    return ""


_WARNED_ONCE: set[str] = set()


def _warn_once(key: str, message: str, *args: object) -> None:
    if key in _WARNED_ONCE:
        return
    _WARNED_ONCE.add(key)
    logger.warning(message, *args)


def _maybe_heal_uuid(note_path: Path, vault_root: Path) -> str:
    from app.services.note_uuid import inbox_uuid_heal_applies
    if not inbox_uuid_heal_applies(note_path, vault_root):
        return ""

    # iCloud File Provider paths can transiently deny writes (EPERM/EACCES) even when
    # the file later becomes writable; retry briefly to avoid leaving inbox notes uuid-less.
    max_attempts = 5
    base_sleep = 0.2

    for attempt in range(max_attempts):
        try:
            healed = ensure_note_uuid(note_path, vault_root=vault_root)
            if healed:
                logger.info("healed uuid for inbox note note_path=%s", note_path)
            return healed
        except OSError as exc:
            if exc.errno in {errno.EPERM, errno.EACCES, errno.EROFS}:
                if attempt + 1 < max_attempts:
                    time.sleep(base_sleep * (2**attempt))
                    continue
                _warn_once(
                    f"uuid_heal_perm:{note_path}",
                    "uuid heal skipped (permission) note_path=%s errno=%s",
                    note_path,
                    exc.errno,
                )
                return ""
            logger.warning("failed to ensure uuid for %s: %s", note_path, exc)
            return ""
        except Exception as exc:
            logger.warning("failed to ensure uuid for %s: %s", note_path, exc)
            return ""

    return ""


def _ensure_uuid_with_backoff(note_path: Path, *, vault_root: Path) -> str:
    max_attempts = 5
    base_sleep = 0.2

    for attempt in range(max_attempts):
        try:
            healed = ensure_note_uuid(note_path, vault_root=vault_root)
            if healed:
                logger.info("ensured uuid for note note_path=%s", note_path)
            return healed
        except OSError as exc:
            if exc.errno in {errno.EPERM, errno.EACCES, errno.EROFS}:
                if attempt + 1 < max_attempts:
                    time.sleep(base_sleep * (2**attempt))
                    continue
                _warn_once(
                    f"uuid_ensure_perm:{note_path}",
                    "uuid ensure skipped (permission) note_path=%s errno=%s",
                    note_path,
                    exc.errno,
                )
                return ""
            logger.warning("failed to ensure uuid for %s: %s", note_path, exc)
            return ""
        except Exception as exc:
            logger.warning("failed to ensure uuid for %s: %s", note_path, exc)
            return ""

    return ""
def _stabilized_note_text(note_path: Path, *, attempts: int = 6, base_sleep: float = 0.25) -> str | None:
    previous_signature: tuple[float, int, str] | None = None
    for attempt in range(attempts):
        try:
            before = note_path.stat()
            raw_text, raw_version = read_note_text_with_version(note_path)
            after = note_path.stat()
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.EPERM, errno.EACCES, errno.EROFS}:
                if attempt + 1 < attempts:
                    time.sleep(base_sleep * (2**attempt))
                    continue
                return None
            raise
        signature = (
            float(after.st_mtime),
            int(after.st_size),
            raw_version,
        )
        if before.st_mtime == after.st_mtime and before.st_size == after.st_size:
            if signature == previous_signature:
                return raw_text
            previous_signature = signature
        if attempt + 1 < attempts:
            time.sleep(base_sleep * (2**attempt))
    return None


def _outbox_audit_path() -> Path:
    return Path(os.getenv("INDEX_OUTBOX_PATH", "/app/tmp/index-outbox.jsonl")).expanduser()


def _payload_retry_count(payload: Mapping[str, Any]) -> int:
    raw = payload.get("_worker_retry_count")
    if raw is None:
        return 0
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 0


def _retry_exhausted(payload: Mapping[str, Any]) -> bool:
    return _payload_retry_count(payload) >= _MAX_TRANSIENT_RETRY_ATTEMPTS


def _original_event_id(payload: Mapping[str, Any], explicit_event_id: str | None) -> str:
    if explicit_event_id:
        return explicit_event_id
    raw = payload.get("event_id") or payload.get("original_event_id")
    return str(raw) if raw else ""


def _emit_retry_dead_letter(
    topic: str,
    payload: Mapping[str, Any],
    *,
    note_path: Path,
    reason: str,
    retry_count: int,
    trace_id: str | None,
    original_event_id: str | None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
) -> None:
    event = make_outbox_event(
        OUTBOX_EVENT_DEAD_LETTERED,
        source="worker",
        trace_id=trace_id or str(payload.get("trace_id") or "") or None,
        payload={
            "original_topic": topic,
            "original_event_id": _original_event_id(payload, original_event_id),
            "note_path": str(note_path),
            "reason": reason,
            "retry_count": retry_count,
        },
        event_provenance=_configured_event_provenance(),
    )
    append_jsonl_outbox_event(_outbox_audit_path(), event, default_source="worker")
    if _use_db_outbox():
        # Attempt-scoped key (topic, original event id/path, retry count) so a
        # retried audit write dedups but a later genuine re-exhaustion at a new
        # attempt count is NOT swallowed (I-E1).
        write_outbox_event(
            event,
            idempotency_key=derive_idempotency_key(
                OUTBOX_EVENT_DEAD_LETTERED,
                _original_event_id(payload, original_event_id) or str(note_path),
                f"retry-exhausted:{reason}:{retry_count}",
            ),
            vault_binding_id=source_vault_binding_id,
            producer="worker.retry_dead_letter",
        )


def _dead_letter_outbox_message(
    topic: str | None,
    payload: Mapping[str, Any],
    *,
    message_id: str,
    reason: str,
    attempts: int,
    trace_id: str | None,
    error: str,
    conn: Any = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    handlers: WorkerHandlers | None = None,
) -> None:
    """Audit a poison outbox row that exceeded the dispatch-attempt budget.

    Writes an ``outbox.event.dead_lettered`` record to the JSONL audit sink (and the
    DB outbox when enabled) so the drop is observable. Best-effort: a failure here must
    not re-block the queue, so exceptions are swallowed after logging.

    ``conn`` (#3930): when the caller shares its manual-commit connection so the
    audit row commits atomically with the surrounding bookkeeping, the DB write
    runs inside a savepoint (``conn.transaction()``) — its failure rolls back
    only the audit insert, never the caller's transaction, preserving the
    best-effort contract (the ack must still commit).
    """
    try:
        event = make_outbox_event(
            OUTBOX_EVENT_DEAD_LETTERED,
            source="worker",
            trace_id=trace_id or str(payload.get("trace_id") or "") or None,
            payload={
                "original_topic": topic,
                "original_event_id": _original_event_id(payload, None),
                "outbox_id": message_id,
                "reason": reason,
                "attempts": attempts,
                "error": error,
            },
            event_provenance=_configured_event_provenance(),
        )
        append_jsonl_outbox_event(_outbox_audit_path(), event, default_source="worker")
        if _use_db_outbox():
            # Keyed on (topic, poisoned outbox row id, attempts): duplicate
            # audit emission for the same drop dedups; a later re-poisoning at
            # a different attempt count produces a distinct row (I-E1).
            key = derive_idempotency_key(
                OUTBOX_EVENT_DEAD_LETTERED,
                str(message_id),
                f"poison:{attempts}",
            )
            if conn is not None:
                with conn.transaction():
                    write_outbox_event(
                        event,
                        conn=conn,
                        idempotency_key=key,
                        vault_binding_id=source_vault_binding_id,
                        producer="worker.dead_letter",
                    )
            else:
                write_outbox_event(
                    event,
                    idempotency_key=key,
                    vault_binding_id=source_vault_binding_id,
                    producer="worker.dead_letter",
                )
        logger.warning(
            "worker dead-lettered poison outbox row topic=%s id=%s reason=%s attempts=%s",
            topic,
            message_id,
            reason,
            attempts,
        )
    except Exception:
        logger.exception(
            "worker dead-letter audit failed topic=%s id=%s reason=%s",
            topic,
            message_id,
            reason,
        )
    _draft_schema_violation_case(
        handlers=handlers,
        topic=topic,
        reason=reason,
        event_id=_original_event_id(payload, None) or message_id,
        payload=payload,
        trace_id=trace_id,
    )


def _dead_letter_and_ack(
    message_id: Any,
    *,
    topic: str | None,
    payload: Mapping[str, Any],
    reason: str,
    attempts: int,
    trace_id: str | None,
    error: str,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    handlers: WorkerHandlers | None = None,
) -> None:
    """Write the dead-letter audit row and ack the poisoned row atomically (#3930).

    One canonical manual-commit connection carries both statements so a crash
    between them cannot strand an audited-but-unacked row (which would re-poll
    and duplicate work on restart). When the canonical connection is
    unavailable, degrade to the historical per-call autocommit sequence —
    at-least-once semantics hold either way (the attempt-scoped idempotency
    key dedups the audit row on a same-attempt retry).
    """
    conn = open_outbox_txn_conn()
    if conn is None:
        _dead_letter_outbox_message(
            topic,
            payload,
            message_id=str(message_id or ""),
            reason=reason,
            attempts=attempts,
            trace_id=trace_id,
            error=error,
            source_vault_binding_id=source_vault_binding_id,
            handlers=handlers,
        )
        ack_outbox(message_id)
        return
    try:
        # Outermost transaction block: the connection is fresh/idle here, so
        # this BEGINs and commits both statements on clean exit. Without it,
        # the dead-letter helper's own savepoint block would be the outermost
        # transaction on this connection and psycopg3 would commit the audit
        # insert on block exit — before the ack, i.e. two transactions again.
        with conn.transaction():
            _dead_letter_outbox_message(
                topic,
                payload,
                message_id=str(message_id or ""),
                reason=reason,
                attempts=attempts,
                trace_id=trace_id,
                error=error,
                conn=conn,
                source_vault_binding_id=source_vault_binding_id,
                handlers=handlers,
            )
            ack_outbox(conn, message_id)
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - close is best-effort
            pass


def _record_failed_dispatch(
    message_id: Any,
    *,
    topic: str | None,
    payload: Mapping[str, Any],
    trace_id: str | None,
    error: BaseException,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    index_preflight: bool = False,
) -> bool:
    """Record one failed dispatch: bump the poison budget, dead-letter at the cap.

    Returns True when the row was dead-lettered and acked (the caller moves on
    to the next row) and False when the row stays pending (the caller re-raises
    so the supervised worker crash-retries; at-least-once).

    On the canonical connection all bookkeeping for this failure commits as ONE
    transaction (#3930): below the cap the attempts bump commits alone, making
    the poison budget durable across the crash-retry (#2252); at the cap bump +
    dead-letter audit + ack commit together, so a crash between the statements
    rolls the whole cycle back instead of stranding partial state (a row
    durably ``attempts == max`` yet undelivered, then a duplicate dead-letter
    audit row under ``poison:<n+1>`` on the next cycle). When the canonical
    connection is unavailable, degrade to the historical per-call autocommit
    sequence.
    """
    reason = f"dispatch_failed:{type(error).__name__}"
    conn = open_outbox_txn_conn()
    if conn is None:
        if index_preflight:
            raise SingletonEffectBlocked("index preflight failure could not be recorded safely")
        attempts = 0
        try:
            attempts = bump_outbox_attempts(message_id)
        except Exception:
            logger.exception(
                "worker failed to record dispatch attempt topic=%s id=%s",
                topic,
                message_id,
            )
        if attempts and attempts >= _resolve_max_dispatch_attempts():
            _dead_letter_outbox_message(
                topic,
                payload,
                message_id=str(message_id or ""),
                reason=reason,
                attempts=attempts,
                trace_id=trace_id,
                error=str(error),
                source_vault_binding_id=source_vault_binding_id,
            )
            ack_outbox(message_id)
            return True
        return False
    try:
        attempts = 0
        try:
            attempts = (
                bump_index_preflight_attempts(conn, str(message_id))
                if index_preflight else bump_outbox_attempts(conn, message_id)
            )
            if index_preflight and not attempts:
                raise SingletonEffectBlocked("index preflight row requires reconciliation")
        except Exception:
            if index_preflight:
                raise
            logger.exception(
                "worker failed to record dispatch attempt topic=%s id=%s",
                topic,
                message_id,
            )
            try:
                conn.rollback()
            except Exception:  # pragma: no cover - rollback is best-effort
                pass
        if attempts and attempts >= _resolve_max_dispatch_attempts():
            _dead_letter_outbox_message(
                topic,
                payload,
                message_id=str(message_id or ""),
                reason=reason,
                attempts=attempts,
                trace_id=trace_id,
                error=str(error),
                conn=conn,
                source_vault_binding_id=source_vault_binding_id,
            )
            # Ack and commit share one guard: either can raise on the same
            # broken-connection fault that would make the other fail too, and
            # nothing durable happens on this connection unless both succeed
            # (the ack itself rolls back with the rest of the transaction if
            # only commit fails) — fall through to the same "not resolved"
            # signal the below-cap path returns: the caller re-raises the
            # original dispatch error for crash-retry, instead of a new
            # ack/commit-failure exception masking it.
            return _ack_and_commit_or_log(conn, message_id=message_id, topic=topic)
        _commit_or_log(conn, topic=topic, message_id=message_id)
        return False
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - close is best-effort
            pass


def _commit_or_log(conn: Any, *, topic: str | None, message_id: Any) -> bool:
    """Commit ``conn``, logging (not raising) on failure.

    A raise here would replace the caller's own dispatch-failure exception
    with an unrelated commit-failure exception by the time it reaches the
    `except Exception as handler_exc: ... raise` re-raise in `run()` (#3930
    review) — the row stays safely pending either way (nothing committed), so
    the caller only needs a bool to decide whether bookkeeping is durable.
    """
    try:
        conn.commit()
    except Exception:
        logger.exception(
            "worker failed to commit dispatch-failure bookkeeping topic=%s id=%s",
            topic,
            message_id,
        )
        return False
    return True


def _ack_and_commit_or_log(conn: Any, *, message_id: Any, topic: str | None) -> bool:
    """Ack ``message_id`` and commit ``conn``, logging (not raising) on failure.

    Same rationale as :func:`_commit_or_log`, extended to the ack call: a bare
    `ack_outbox(conn, message_id)` before the commit shares the identical
    broken-connection failure surface as `conn.commit()` and can equally raise
    and mask the caller's original dispatch error (#3930 round-2 review) —
    both statements are guarded by the same try so either failure degrades to
    the same "not resolved" bool instead of propagating.
    """
    try:
        ack_outbox(conn, message_id)
        conn.commit()
    except Exception:
        logger.exception(
            "worker failed to ack/commit dispatch-failure bookkeeping topic=%s id=%s",
            topic,
            message_id,
        )
        return False
    return True


def _draft_schema_violation_case(
    *,
    topic: str | None,
    reason: str,
    event_id: str,
    payload: Mapping[str, Any],
    trace_id: str | None,
    handlers: WorkerHandlers | None = None,
) -> None:
    """Draft a schema-violation dead-letter as an eval-case candidate (KERNEL-15, #2777).

    Best-effort and additive to the dead-letter audit above: a failure here
    (including no vault selected, or WriteGuard blocking writes) must never
    re-block the queue or mask the underlying dead-letter, so every exception
    is caught and logged, never re-raised.
    """
    try:
        if handlers is None or handlers.is_schema_violation_reason is None:
            return
        if not handlers.is_schema_violation_reason(reason):
            return
        vault_root = _resolve_optional_vault_root(None)
        if vault_root is None:
            return
        _require_handler(handlers, "draft_dead_letter_case")(
            vault_root=vault_root,
            topic=topic or "",
            reason=reason,
            event_id=event_id,
            payload=payload,
            trace_id=trace_id,
        )
    except Exception:
        logger.exception(
            "worker failure-to-eval draft failed topic=%s reason=%s",
            topic,
            reason,
        )


def _queue_transient_retry(
    topic: str,
    payload: Mapping[str, Any],
    *,
    note_path: Path,
    reason: str,
    trace_id: str | None = None,
    original_event_id: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    payload_schema: str | None = None,
) -> bool:
    """Re-emit ``payload`` with the three typed ``_worker_retry_*`` fields.

    ``payload_schema`` is the source row's dispatch schema ref (#5704): the
    retry row is validated and tagged under that same version (``v0`` stays
    untagged/log-only), never silently upgraded to the current closed schema.
    ``None`` (direct callers outside dispatch) uses the current version.
    """
    retry_count = _payload_retry_count(payload)
    if retry_count >= _MAX_TRANSIENT_RETRY_ATTEMPTS:
        try:
            _emit_retry_dead_letter(
                topic,
                payload,
                note_path=note_path,
                reason=reason,
                retry_count=retry_count,
                trace_id=trace_id,
                original_event_id=original_event_id,
                source_vault_binding_id=source_vault_binding_id,
            )
        except Exception:
            logger.exception(
                "worker retry dead-letter emit failed topic=%s note_path=%s reason=%s retry_count=%s",
                topic,
                note_path,
                reason,
                retry_count,
            )
        logger.warning(
            "worker retry exhausted topic=%s note_path=%s reason=%s retry_count=%s",
            topic,
            note_path,
            reason,
            retry_count,
        )
        return False

    retry_payload = dict(payload)
    retry_payload["_worker_retry_count"] = retry_count + 1
    retry_payload["_worker_retry_reason"] = reason
    retry_payload["_worker_retry_enqueued_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    retry_event = new_event(
        event_type=topic,
        payload=retry_payload,
        trace_id=trace_id or str(payload.get("trace_id") or "") or None,
        source="worker",
        event_provenance=_configured_event_provenance(),
    )

    try:
        if _use_db_outbox():
            # Attempt-scoped key (topic, original event id/path, retry:<n>) so
            # each retry attempt is a distinct row (intentional re-emission),
            # while a duplicate enqueue of the same attempt dedups (I-E1).
            write_outbox_event(
                retry_event,
                idempotency_key=derive_idempotency_key(
                    topic,
                    _original_event_id(payload, original_event_id) or str(note_path),
                    f"retry:{retry_count + 1}:{reason}",
                ),
                required_db=True,
                vault_binding_id=source_vault_binding_id,
                payload_schema=payload_schema,
                producer="worker.transient_retry",
            )
        else:
            append_jsonl_outbox_event(_outbox_audit_path(), retry_event, default_source="worker")
    except Exception:
        logger.exception(
            "worker retry enqueue failed topic=%s note_path=%s reason=%s retry_count=%s",
            topic,
            note_path,
            reason,
            retry_count + 1,
        )
        return False

    logger.info(
        "worker retry queued topic=%s note_path=%s reason=%s retry_count=%s",
        topic,
        note_path,
        reason,
        retry_count + 1,
    )
    return True



def handle_panel_scan_requested(
    payload: Mapping[str, Any],
    *,
    vault_root: Path | None = None,
    trace_id: str | None = None,
    scan_requested_ts: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    payload_schema: str | None = None,
    handlers: WorkerHandlers | None = None,
) -> WorkerPanelSummary:
    resolved_root = _resolve_vault_root(vault_root)
    note_path = _note_path_from_payload(payload, vault_root=resolved_root)
    if is_companion_path(note_path, resolved_root):
        logger.info("panel scan skipped: companion continuity file")
        return WorkerPanelSummary(emitted=0)

    # Capture runtime start timestamp for latency tracking
    runtime_start_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    trace_id = trace_id or str(payload.get("trace_id") or "") or None

    raw_text = _stabilized_note_text(note_path)
    if raw_text is None:
        if not _queue_transient_retry(
            PANEL_SCAN_REQUESTED,
            payload,
            note_path=note_path,
            reason="file_unstable",
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
            payload_schema=payload_schema,
        ):
            if _retry_exhausted(payload):
                logger.warning("panel scan dropped after exhausted retries (file unstable) note_path=%s", note_path)
                return WorkerPanelSummary(emitted=0, deferred=False)
            raise TransientRetryEnqueueError(f"failed to queue retry for unstable panel note: {note_path}")
        logger.info("panel scan deferred (file unstable) note_path=%s", note_path)
        return WorkerPanelSummary(emitted=0, deferred=True)

    frontmatter, _ = load_frontmatter(raw_text)
    if isinstance(frontmatter, dict) and is_read_only_derived_artifact(frontmatter):
        logger.info("panel scan skipped: read-only derived artifact")
        return WorkerPanelSummary(emitted=0)

    note_uuid = _normalize_uuid_value(frontmatter.get("uuid") if isinstance(frontmatter, dict) else None)
    _assert_profile_ingestible(
        note_path,
        vault_root=resolved_root,
        note_uuid=(frontmatter.get("uuid") or frontmatter.get("id"))
        if isinstance(frontmatter, dict)
        else None,
        source_text=raw_text,
    )
    healed_uuid = ""
    if not note_uuid:
        healed_uuid = _maybe_heal_uuid(note_path, resolved_root)
        raw_text = _stabilized_note_text(note_path) or raw_text
        frontmatter, _ = load_frontmatter(raw_text)
        note_uuid = _normalize_uuid_value(frontmatter.get("uuid") if isinstance(frontmatter, dict) else None) or healed_uuid

    if not note_uuid:
        if not _queue_transient_retry(
            PANEL_SCAN_REQUESTED,
            payload,
            note_path=note_path,
            reason="missing_uuid",
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
            payload_schema=payload_schema,
        ):
            if _retry_exhausted(payload):
                logger.warning("panel scan dropped after exhausted retries (missing uuid) note_path=%s", note_path)
                return WorkerPanelSummary(emitted=0, deferred=False)
            raise TransientRetryEnqueueError(f"failed to queue retry for missing panel note uuid: {note_path}")
        logger.info("panel scan skipped (missing uuid) note_path=%s", note_path)
        return WorkerPanelSummary(emitted=0, deferred=True)

    try:
        UUID(note_uuid)
    except (AttributeError, TypeError, ValueError) as exc:
        raise InvalidPanelNoteUUIDDispatchError(note_uuid) from exc

    # The scan event carries the retained vault UUID. Historical rows may map
    # it to a different canonical objects.id; all ObjectStore-facing refresh,
    # intent, and writeback work must use that canonical key.
    canonical_note_id = resolve_canonical_object_id(note_uuid)

    refresh_panel = _require_handler(handlers, "refresh_panel")
    execute_panel = _require_handler(handlers, "execute_panel")
    refresh_panel(
        note_uuid=canonical_note_id,
        note_path=note_path,
        raw_text=raw_text,
        trace_id=trace_id or "",
        vault_root=resolved_root,
    )

    execution = execute_panel(
        canonical_note_id,
        trace_id=trace_id,
        outbox_path=_outbox_audit_path(),
        vault_root=resolved_root,
        vault_uuid=note_uuid,
        persist_created_to_db=_use_db_outbox(),
        # Only watchers emit panel.scan.requested: this is an automatic run and
        # must honour the catalog's manual_only/watcher_allowed gate (#6675).
        trigger="watcher",
        # The sentinel is the carrier-free/legacy row attribution: those runs stamp
        # the live compatibility binding. Any other binding is the producing vault.
        producing_binding_id=(
            source_vault_binding_id
            if source_vault_binding_id != COMPATIBILITY_BINDING_ID
            else None
        ),
    )
    emitted = execution.emitted_count

    # Emit latency summary for this sync-chain event
    try:
        runtime_complete_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        # scan_requested_ts from event envelope, file_detection_ts from payload.mtime_iso
        scan_requested_ts = scan_requested_ts or str(payload.get("timestamp", ""))
        file_detection_ts = str(payload.get("mtime_iso") or "")

        # If mtime_iso is not available, try to derive from timestamp as fallback
        if not file_detection_ts:
            file_detection_ts = scan_requested_ts

        if trace_id and file_detection_ts and scan_requested_ts:
            # Content-derived dedup (#2881): keyed on the observation's own
            # stable timestamps (same across a redelivered dispatch of the
            # same outbox row), never the wall-clock runtime_start/complete
            # timestamps computed fresh on every dispatch.
            summary_key = derive_idempotency_key(
                "sync.latency.summary",
                note_uuid,
                payload_fingerprint(
                    {
                        "scan_requested_ts": scan_requested_ts,
                        "file_detection_ts": file_detection_ts,
                    }
                ),
            )
            if _PANEL_LATENCY_SUMMARY_DEDUP.seen(summary_key):
                logger.debug(
                    "latency summary skipped (duplicate observation) trace_id=%s note_uuid=%s",
                    trace_id,
                    note_uuid,
                )
            else:
                correlation = SyncChainCorrelationData(
                    trace_id=trace_id,
                    note_uuid=note_uuid,
                    note_path=str(note_path.relative_to(resolved_root)),
                    file_detection_ts=file_detection_ts,
                    scan_requested_ts=scan_requested_ts,
                    runtime_start_ts=runtime_start_ts,
                )
                latency_payload = correlation.complete(completion_ts=runtime_complete_ts)
                latency_event = SyncLatencySummaryEvent(
                    trace_id=trace_id,
                    payload=latency_payload,
                )
                outbox_path_obj = _outbox_audit_path()
                append_jsonl_outbox_event(
                    outbox_path_obj, latency_event, default_source="worker"
                )
                logger.info(
                    "latency summary emitted trace_id=%s note_uuid=%s end_to_end_ms=%s",
                    trace_id,
                    note_uuid,
                    latency_payload.end_to_end_ms,
                )
    except Exception as exc:
        logger.warning("failed to emit latency summary: %s", exc)

    if emitted:
        logger.info("panel scan handled note_path=%s note_uuid=%s emitted=%s", note_path, note_uuid, emitted)
    else:
        logger.info("panel scan produced no events note_path=%s note_uuid=%s", note_path, note_uuid)
    return WorkerPanelSummary(emitted=emitted)


def _use_db_outbox() -> bool:
    backend = (os.getenv("STORE_BACKEND") or "").strip().lower()
    return backend == "pg" or bool(os.getenv("DATABASE_URL") or os.getenv("DB_DSN"))


@dataclass(frozen=True)
class RegistrySourceIdentityResult:
    note_path: Path
    raw_text: str
    frontmatter: dict[str, Any]
    body: str
    frontmatter_error: object | None
    content: str
    note_uuid: str


def _assert_strict_companion_storage_boundary(vault_root: Path) -> None:
    """Refuse configured companion storage that traverses aliases or non-directories."""
    sentinel_uuid = "00000000-0000-0000-0000-000000000000"
    directories = tuple(dict.fromkeys((
        companion_path(sentinel_uuid, vault_root).parent,
        Path("_system/companions"),
    )))
    for relative in directories:
        if (
            relative.is_absolute()
            or not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise ValueError("companion storage path is not vault-relative")
        candidate = vault_root
        for part in relative.parts:
            candidate = candidate / part
            if not os.path.lexists(candidate):
                continue
            try:
                observed = candidate.lstat()
            except OSError:
                raise ValueError("companion storage boundary is unreadable") from None
            if stat.S_ISLNK(observed.st_mode):
                raise ValueError("companion storage boundary contains an alias")
            if not stat.S_ISDIR(observed.st_mode):
                raise ValueError("companion storage boundary is not a directory")


def _strict_registry_companion_write_required(
    vault_root: Path, note_uuid: str, relative_path: str, content_hash: str,
) -> bool:
    """Read the strict producer's existing evidence; never repair or write it."""
    canonical_path = vault_root / companion_path(note_uuid, vault_root)
    legacy_path = vault_root / "_system" / "companions" / f"{note_uuid}.md"
    existing_paths: list[Path] = []
    for candidate in dict.fromkeys((canonical_path, legacy_path)):
        if not os.path.lexists(candidate):
            continue
        try:
            observed = candidate.lstat()
        except OSError:
            raise ValueError("companion evidence is unreadable") from None
        if not stat.S_ISREG(observed.st_mode):
            raise ValueError("companion evidence is not a regular file")
        existing_paths.append(candidate)
    if len(existing_paths) > 1:
        raise ValueError("companion identity is ambiguous")
    existing = read_companion(vault_root, note_uuid)
    if existing_paths and existing is None:
        raise ValueError("companion evidence is malformed")
    if existing is not None:
        if (_normalize_uuid_value(existing.uuid) != note_uuid
                or existing.source_ref != relative_path):
            raise ValueError("companion identity conflicts with source")
        if existing.content_hash == content_hash:
            return False
        if canonical_path not in existing_paths:
            raise ValueError("legacy companion cannot be overwritten")
    return True


def _validate_strict_registry_source_identity(
    note_path: Path, *, vault_root: Path, source_text: str,
    frontmatter: Mapping[str, Any], body: str,
) -> str:
    """Shared read-only input guard for full-selection admission and production.

    Missing identity remains the ordinary producer's creation case. Existing
    identity, protected sources and companion evidence use its exact guards.
    Production rechecks companion evidence again immediately before writing.
    """
    _assert_profile_ingestible(
        note_path, vault_root=vault_root,
        note_uuid=frontmatter.get("uuid") or frontmatter.get("id"),
        source_text=source_text,
    )
    declared = _normalize_uuid_value(frontmatter.get("uuid") or frontmatter.get("id"))
    if declared:
        try:
            if str(UUID(declared)) != declared:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("source identity is not a canonical UUID") from None
    _assert_strict_companion_storage_boundary(vault_root)
    if declared:
        _strict_registry_companion_write_required(
            vault_root, declared, str(note_path.relative_to(vault_root)),
            hashlib.sha256(canonical_product_body_text(body).encode("utf-8")).hexdigest(),
        )
    return declared


def persist_registry_source_identity(
    payload: Mapping[str, Any],
    *,
    vault_root: Path | None = None,
    trace_id: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    payload_schema: str | None = None,
    allow_retry_enqueue: bool = True,
    require_persisted_evidence: bool = False,
) -> RegistrySourceIdentityResult | None:
    """Run the ordinary registry lane's identity and companion phase."""
    resolved_root = _resolve_vault_root(vault_root)
    note_path = _note_path_from_payload(payload, vault_root=resolved_root)
    if is_companion_path(note_path, resolved_root):
        raise ValueError("companion continuity files are not ingest sources")

    raw_text = _stabilized_note_text(note_path)
    if raw_text is None:
        if not allow_retry_enqueue:
            return None
        if not _queue_transient_retry(
            INGEST_VAULT_CHANGED,
            payload,
            note_path=note_path,
            reason="missing_or_unstable_note",
            trace_id=trace_id,
            source_vault_binding_id=source_vault_binding_id,
            payload_schema=payload_schema,
        ):
            if _retry_exhausted(payload):
                logger.warning("ingest dropped after exhausted retries note_path=%s", note_path)
                return None
            raise TransientRetryEnqueueError(
                f"failed to queue retry for missing or unstable note: {note_path}"
            )
        logger.warning("ingest skipped (missing note) note_path=%s", note_path)
        return None

    frontmatter, body, frontmatter_error = parse_bounded_frontmatter(raw_text)
    if require_persisted_evidence:
        declared_uuid = _validate_strict_registry_source_identity(
            note_path, vault_root=resolved_root, source_text=raw_text,
            frontmatter=frontmatter, body=body,
        )
    else:
        _assert_profile_ingestible(
            note_path, vault_root=resolved_root,
            note_uuid=frontmatter.get("uuid") or frontmatter.get("id"),
            source_text=raw_text,
        )
        declared_uuid = _normalize_uuid_value(frontmatter.get("uuid") or frontmatter.get("id"))
    healed_uuid = (
        ""
        if require_persisted_evidence and declared_uuid
        else _maybe_heal_uuid(note_path, resolved_root)
    )
    # Canonicalize on the AI-panel-stripped body (KERNEL-06, #2768 fix): the panel
    # agent writes both the `%% AI:Start/End %%` fence contents and a separate
    # `> [!info]- AI status` receipt callout back into the note body on disk (see
    # app/agents/panel_agent/runtime.py write_text / app/agents/panel/writeback.py
    # write_receipts). The receipt callout carries a per-run timestamp, so the raw
    # body mutates between first ingest and a later reingest of the same source
    # content even when nothing the human wrote changed. Hashing the raw body made
    # `provenance.content_hash` (and the companion content_hash) non-deterministic
    # across reruns, breaking registry-chain rerun idempotence. Stripping both
    # panel artifacts here — once, before `content` fans out to the store_objects
    # payload, the vector-index content_hash stamp, and the companion hash — keeps
    # all three consumers looking at the same canonical source body.
    content = canonical_product_body_text(body)

    note_uuid = declared_uuid
    if not note_uuid and healed_uuid:
        note_uuid = healed_uuid
    if not note_uuid:
        note_uuid = _ensure_uuid_with_backoff(note_path, vault_root=resolved_root)
        if note_uuid:
            raw_text = _stabilized_note_text(note_path) or raw_text
            frontmatter, body, frontmatter_error = parse_bounded_frontmatter(raw_text)
            content = canonical_product_body_text(body)

    if not note_uuid:
        logger.debug("note missing uuid after heal attempt note_path=%s", note_path)
    else:
        if require_persisted_evidence:
            persisted_text = _stabilized_note_text(note_path)
            if persisted_text is None:
                raise ValueError("source identity readback unavailable")
            persisted_frontmatter, persisted_body, persisted_error = (
                parse_bounded_frontmatter(persisted_text)
            )
            if (
                persisted_error is not None
                or _normalize_uuid_value(
                    persisted_frontmatter.get("uuid")
                    or persisted_frontmatter.get("id")
                )
                != note_uuid
            ):
                raise ValueError("source identity did not persist")
            try:
                if str(UUID(note_uuid)) != note_uuid:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise ValueError("source identity is not a canonical UUID") from None
            raw_text = persisted_text
            frontmatter = persisted_frontmatter
            body = persisted_body
            frontmatter_error = persisted_error
            content = canonical_product_body_text(body)
        try:
            rel_path = note_path.relative_to(resolved_root)
            text_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
            companion = CompanionNote(
                uuid=note_uuid,
                source_ref=str(rel_path),
                title=str(frontmatter.get("title") or note_path.stem),
                content_hash=text_sha256,
                ingest_state="tracked",
                last_ingested=datetime.now(timezone.utc).isoformat(),
                created_by_instance=_resolve_instance_id(),
                attachments=scan_attachments(content),
            )
            write_required = True
            if require_persisted_evidence:
                write_required = _strict_registry_companion_write_required(
                    resolved_root, note_uuid, str(rel_path), text_sha256,
                )
            if write_required:
                if require_persisted_evidence:
                    _assert_strict_companion_storage_boundary(resolved_root)
                write_companion(resolved_root, companion)
        except OSError as exc:
            if require_persisted_evidence:
                raise
            if exc.errno in {errno.EPERM, errno.EACCES, errno.EROFS}:
                _warn_once(
                    f"companion_write_perm:{note_path}",
                    "companion write skipped (permission) note_path=%s errno=%s",
                    note_path,
                    exc.errno,
                )
            else:
                raise

    result = RegistrySourceIdentityResult(
        note_path,
        raw_text,
        frontmatter,
        body,
        frontmatter_error,
        content,
        note_uuid,
    )
    if require_persisted_evidence and not note_uuid:
        raise ValueError("source identity did not persist")
    return result


def handle_ingest_vault_changed(
    payload: Mapping[str, Any],
    *,
    vault_root: Path | None = None,
    trace_id: str | None = None,
    source_vault_binding_id: str = COMPATIBILITY_BINDING_ID,
    payload_schema: str | None = None,
) -> WorkerIngestSummary:
    resolved_root = _resolve_vault_root(vault_root)
    note_path = _note_path_from_payload(payload, vault_root=resolved_root)
    if is_companion_path(note_path, resolved_root):
        logger.info("ingest skipped: companion continuity file")
        return WorkerIngestSummary(ingested=0)

    persisted = persist_registry_source_identity(
        payload,
        vault_root=resolved_root,
        trace_id=trace_id,
        source_vault_binding_id=source_vault_binding_id,
        payload_schema=payload_schema,
    )
    if persisted is None:
        return WorkerIngestSummary(ingested=0)

    ingest_obj = watched_note_ingest_object(
        persisted.note_path,
        persisted.frontmatter,
        persisted.body,
        note_uuid=persisted.note_uuid,
        source_text=persisted.raw_text,
        observation=payload,
    )

    handle_ingest_object_created(
        ingest_obj,
        vault_root=resolved_root,
        source_snapshot=(
            None if persisted.frontmatter_error else persisted.raw_text
        ),
    )
    return WorkerIngestSummary(ingested=1)


def handle_note_move_workbench(
    payload: Mapping[str, Any],
    *,
    vault_root: Path | None = None,
    trace_id: str | None = None,
) -> None:
    """Handle a note.move.workbench event from the panel agent.

    Delegates to the Vault Action Layer (app.vault.actions.move_note_to_zone).
    This is the first Tier-2 vault action handler; see app/vault/actions.py for
    the full governed mutation chain and the long-term artifact model.
    """
    from app.vault.actions import move_note_to_zone
    from app.vault.layout import load_layout

    note_path_str = payload.get("note_path")
    if not note_path_str:
        logger.warning(
            "handle_note_move_workbench: missing note_path in payload trace_id=%s",
            trace_id or "-",
        )
        return

    resolved_root = _resolve_vault_root(vault_root)
    try:
        layout = load_layout(resolved_root)
    except Exception as exc:
        logger.warning(
            "handle_note_move_workbench: cannot load vault layout vault_root=%s error=%s trace_id=%s",
            resolved_root,
            exc,
            trace_id or "-",
        )
        return

    params = payload.get("params") or {}
    destination_zone = params.get("destination_zone") or "workbench"
    intent_id = payload.get("action_id") or payload.get("intent_id")
    note_path = Path(str(note_path_str))

    result = move_note_to_zone(
        note_path=note_path,
        destination_zone=destination_zone,
        vault_root=resolved_root,
        layout=layout,
        actor="panel_agent",
        intent_id=str(intent_id) if intent_id else None,
        trace_id=trace_id,
    )

    if result.skipped:
        logger.info(
            "handle_note_move_workbench: skipped reason=%s note_path=%s trace_id=%s",
            result.reason,
            note_path,
            trace_id or "-",
        )
    elif result.mutation_applied:
        logger.info(
            "handle_note_move_workbench: moved from=%s to=%s receipt_written=%s trace_id=%s",
            result.source_path,
            result.destination_path,
            result.receipt_written,
            trace_id or "-",
        )
    else:
        logger.warning(
            "handle_note_move_workbench: move failed reason=%s trace_id=%s",
            result.reason,
            trace_id or "-",
        )


def run(
    interval: float = 0.2,
    startup_retries: int = 30,
    retry_delay: float = 1.0,
    heartbeat_interval: float | None = None,
    log_heartbeat_interval: float | None = None,
    stop_after_ticks: int | None = None,
    handlers: WorkerHandlers | None = None,
) -> None:
    _ensure_logging_configured()

    # Opt-in Prometheus endpoint (builder-ops-stability Issue 6): no-op unless
    # WORKER_METRICS_PORT is set to a positive port.
    maybe_start_worker_metrics_server()

    for attempt in range(startup_retries):
        try:
            bootstrap()
            break
        except Exception as exc:
            if attempt + 1 == startup_retries:
                logger.exception("worker bootstrap failed after %s attempts", startup_retries)
                raise
            logger.warning(
                "worker bootstrap failed (attempt %s/%s): %s",
                attempt + 1,
                startup_retries,
                exc,
            )
            time.sleep(retry_delay)

    # MVR-05D rollout precondition: refuse to activate over live-binding rows the
    # previous image could still dispatch but this worker never will (fail loud).
    # A transient registry/ownership/DB error here is not a refusal: the poll
    # loop below re-resolves the binding and degrades/retries as before.
    startup_root = _resolve_optional_vault_root(None)
    if startup_root is not None:
        try:
            startup_stamp = required_worker_binding_stamp(
                _resolve_worker_binding_runtime(startup_root)
            )
            require_upgrade_drained(startup_stamp)
        except OutboxEnvelopeUpgradeBlocked:
            raise
        except Exception as exc:
            logger.warning("worker envelope preflight could not run at startup: %s", exc)

    # Resolve vault-authored settings at worker startup (SETTINGS-01 / F1): without
    # this the worker's LLM routing / embeddings run on pydantic code defaults.
    # Invalid sources degrade loudly on health rather than crashing the worker.
    try:
        from app.instance.background_supervisor import durable_background_root
        from app.settings.ingestion import ingest_settings

        durable, durable_root = durable_background_root()
        if not durable:
            ingest_settings(reason="worker_startup")
        elif durable_root is not None:
            # MVR-06B: settings follow the durable binding, never the boot env root.
            ingest_settings(reason="worker_startup", vault_root=durable_root)
    except Exception as exc:  # pragma: no cover - defensive; ingest already degrades
        logger.warning("Settings ingestion at worker startup failed: %s", exc)

    heartbeat_interval = heartbeat_interval if heartbeat_interval is not None else float(
        os.getenv("WORKER_HEARTBEAT_INTERVAL", "1")
    )
    heartbeat_path = resolve_worker_heartbeat_path()
    outbox_path = Path(os.getenv("INDEX_OUTBOX_PATH", "/app/tmp/index-outbox.jsonl")).expanduser()

    if log_heartbeat_interval is None:
        raw_log_interval = os.getenv("WORKER_LOG_HEARTBEAT_SECONDS", "60")
        try:
            log_heartbeat_interval = float(raw_log_interval)
        except ValueError:
            log_heartbeat_interval = 60.0
    if log_heartbeat_interval is not None and log_heartbeat_interval <= 0:
        log_heartbeat_interval = None

    processed_by_event: dict[str, int] = {}
    last_processed: dict[str, float] = {}
    idle_max_sleep = _resolve_idle_max_sleep_seconds(interval)
    idle_ticks = 0

    logger.info(
        "worker starting interval=%s idle_max_sleep=%s heartbeat_interval=%s heartbeat_path=%s outbox_path=%s",
        interval,
        idle_max_sleep,
        heartbeat_interval,
        heartbeat_path,
        outbox_path,
    )
    last_log = time.time()

    ticks_total = 0
    processed_total = 0
    errors_total = 0
    last_heartbeat = 0.0
    binding_blocked_pending = 0
    lifecycle_blocked = False

    # The loop polls/dispatches only while a vault is selected. When no vault is
    # bound, ``no_vault_idle`` short-circuits the poll/dispatch body for that tick
    # (heartbeats, logging, sleep, and stop-after-ticks below still run).
    while True:
        ticks_total += 1
        WORKER_LAST_TICK_TIMESTAMP.set(time.time())
        many_supervisor = _many_binding_supervisor()
        if many_supervisor is not None:
            try:
                many_tick = _run_many_binding_tick(many_supervisor)
            except Exception:
                errors_total += 1
                logger.exception("worker many-binding tick failed")
                raise
            processed_total += many_tick.processed
            now = time.time()
            if now - last_heartbeat >= heartbeat_interval:
                write_worker_heartbeat(
                    path=heartbeat_path,
                    ticks_total=ticks_total,
                    errors_total=errors_total,
                    processed_total=processed_total,
                    processed_by_event=processed_by_event,
                    last_processed=last_processed,
                    outbox_path=outbox_path,
                    status=(
                        "background_lifecycle_failed"
                        if many_tick.state == "background_lifecycle_failed"
                        else "running"
                    ),
                    binding_blocked_pending=0,
                    now=now,
                )
                last_heartbeat = now
            if stop_after_ticks is not None and ticks_total >= stop_after_ticks:
                break
            idle_ticks = 0 if many_tick.processed else idle_ticks + 1
            time.sleep(_idle_backoff_sleep(interval, idle_ticks, idle_max_sleep))
            continue
        tick_vault_root = _resolve_optional_vault_root(None)
        no_vault_idle = tick_vault_root is None
        lifecycle_blocked = no_vault_idle and _background_lifecycle_failed()
        if no_vault_idle:
            # No-vault idle guard (#2407): match run_once's runtime decision. With
            # no vault selected the production loop must not poll/dispatch
            # vault-bound rows, since their handlers raise NoVaultSelectedError —
            # a non-transient error that would poison-count and dead-letter the
            # row instead of leaving it queued until a vault is selected.
            logger.debug("worker tick idled: no vault selected")
        handled_row = False
        singleton_blocked = False
        try:
            from app.instance.background_supervisor import (
                BackgroundBindingIdle,
                BackgroundLifecycleBlocked,
            )

            try:
                binding_runtime = (
                    None
                    if tick_vault_root is None
                    else _resolve_worker_binding_runtime(tick_vault_root)
                )
            except BackgroundBindingIdle as exc:
                # MVR-06B: explicit-empty / no-vault durable intent is honest idle, and a
                # failed lifecycle is loud but no effect: it reconciles on the next tick.
                binding_runtime = None
                no_vault_idle = True
                lifecycle_blocked = isinstance(exc, BackgroundLifecycleBlocked)
                if lifecycle_blocked:
                    logger.error("worker tick blocked: %s", exc)
            eligible = eligible_worker_bindings(binding_runtime)
            binding_stamp = required_worker_binding_stamp(binding_runtime)
            message = (
                None
                if no_vault_idle
                else (
                    poll_outbox_one()
                    if eligible is None
                    else poll_outbox_one(
                        eligible_binding_ids=eligible,
                        required_binding_stamp=binding_stamp,
                    )
                )
            )
            binding_blocked_pending = (
                0
                if binding_stamp is None
                else count_deferred_outbox_rows(required_binding_stamp=binding_stamp)
            )
            if message:
                # Reset here too: dedup/dead-letter paths ``continue`` past the sleep.
                handled_row = True
                idle_ticks = 0
                topic = message.get("topic")
                event_ts = time.time()
                if topic not in SINGLETON_EFFECT_TOPICS:
                    processed_total += 1
                    WORKER_PROCESSED.inc()
                    if topic:
                        processed_by_event[topic] = processed_by_event.get(topic, 0) + 1
                        last_processed[topic] = event_ts

                event_id = _event_id_from_message(message)
                if topic not in SINGLETON_EFFECT_TOPICS and event_id and _EVENT_DEDUP.seen(event_id):
                    # Known-duplicate no-op (#2963): this event_id was already
                    # dispatched earlier in this process lifetime. Ack the row so it advances
                    # instead of leaving it queued. poll_outbox_one always returns
                    # the oldest un-acked row, so an un-acked known-duplicate would
                    # be re-polled every tick, .seen() would keep returning True,
                    # and the loop would `continue` forever on it -- a silent
                    # head-of-line stall (a softer echo of the #2252 stall) that
                    # also starves every downstream row. The row IS handled here
                    # (a deduplicated no-op), so acking it is the receipt.
                    with worker_effect_window(message, runtime=binding_runtime):
                        ack_outbox(message["id"])
                    continue

                payload = message.get("payload") or {}
                if event_id and isinstance(payload, Mapping) and not payload.get("event_id"):
                    payload = dict(payload)
                    payload["event_id"] = event_id
                trace_id = (
                    payload.get("trace_id")
                    or message.get("trace_id")
                    or _trace_id_from_envelope(message.get("event"))
                    or "-"
                )

                handler_note_path: str | None = None
                if topic == INGEST_VAULT_CHANGED:
                    try:
                        resolved_root = _resolve_vault_root(None)
                        handler_note_path = str(_note_path_from_payload(payload, vault_root=resolved_root))
                    except Exception:
                        handler_note_path = None

                with worker_effect_window(
                    message, runtime=binding_runtime
                ), start_span("worker.consume", trace_id, {"topic": topic}):
                    guarded: _IndexEffectAdmission | bool = False
                    try:
                        dispatch_handlers, guarded = _dispatch_admission(message, handlers)
                        # Dispatch through the single shared table so run() and
                        # run_once cannot diverge on which topics are supported (#2407).
                        _dispatch_topic(
                            topic,
                            payload,
                            trace_id=trace_id,
                            message=message,
                            event_id=event_id,
                            vault_root=tick_vault_root,
                            handlers=dispatch_handlers,
                        )
                        _require_index_admission(guarded)
                    except SingletonEffectBlocked:
                        raise
                    except InvalidPanelNoteUUIDDispatchError as uuid_exc:
                        # The worker raises this only before Panel refresh/execution.
                        errors_total += 1
                        logger.warning(
                            "worker dead-lettered malformed panel note uuid topic=%s id=%s",
                            topic,
                            message.get("id"),
                        )
                        _dead_letter_and_ack(
                            message["id"],
                            topic=topic,
                            payload=payload,
                            reason=INVALID_NOTE_UUID_REASON,
                            attempts=0,
                            trace_id=None if trace_id == "-" else trace_id,
                            error=str(uuid_exc),
                            source_vault_binding_id=str(
                                message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                            ),
                        )
                        if guarded:
                            processed_total += 1
                            WORKER_PROCESSED.inc()
                            if topic:
                                processed_by_event[topic] = processed_by_event.get(topic, 0) + 1
                                last_processed[topic] = time.time()
                        continue
                    except SchemaViolationDispatchError as schema_exc:
                        if guarded:
                            raise
                        # Immediate dead-letter (KERNEL-08, #2770): a registered-schema
                        # violation is never transient and never worth a retry budget —
                        # the payload is structurally invalid, not intermittently
                        # unavailable, so dispatch never partially processes it.
                        errors_total += 1
                        logger.warning(
                            "worker dead-lettered schema violation topic=%s id=%s reason=%s",
                            topic,
                            message.get("id"),
                            schema_exc.violation.reason,
                        )
                        _dead_letter_and_ack(
                            message["id"],
                            topic=topic,
                            payload=payload,
                            reason=SCHEMA_VIOLATION_REASON,
                            handlers=handlers,
                            attempts=0,
                            trace_id=None if trace_id == "-" else trace_id,
                            error=str(schema_exc),
                            source_vault_binding_id=str(
                                message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                            ),
                        )
                        continue
                    except Exception as handler_exc:
                        if guarded or isinstance(handler_exc, MissingWorkerHandler):
                            # Keep any admitted effect fenced. A missing handler is
                            # a configuration refusal, never a poison-row failure.
                            raise
                        logger.exception(
                            "worker handler failed topic=%s trace_id=%s note_path=%s",
                            topic,
                            trace_id,
                            handler_note_path or "-",
                        )
                        failure = classify_dispatch_failure(handler_exc)
                        if failure is DispatchFailure.INDETERMINATE:
                            if isinstance(guarded, _IndexEffectAdmission):
                                guarded()
                            # A sent request cannot safely be dispatched again.
                            _dead_letter_and_ack(
                                message["id"], topic=topic, payload=payload,
                                reason="dispatch_indeterminate", attempts=0,
                                trace_id=None if trace_id == "-" else trace_id,
                                error=str(handler_exc),
                                source_vault_binding_id=str(
                                    message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                                ),
                            )
                            errors_total += 1
                            continue
                        if failure is DispatchFailure.TRANSIENT:
                            logger.warning(
                                "worker transient handler failure; keeping outbox row pending "
                                "topic=%s id=%s error=%s",
                                topic,
                                message.get("id"),
                                type(handler_exc).__name__,
                            )
                            raise
                        # Bound retries per row so a single un-handleable (poison) event
                        # cannot crash-loop the worker at the head of the queue and
                        # block every following row (the processed_total=0 stall, #2252).
                        # The bump, dead-letter audit, and ack commit as one
                        # transaction on one connection (#3930).
                        if _record_failed_dispatch(
                            message["id"],
                            topic=topic,
                            payload=payload,
                            trace_id=None if trace_id == "-" else trace_id,
                            error=handler_exc,
                            index_preflight=isinstance(guarded, _IndexEffectAdmission),
                            source_vault_binding_id=str(
                                message.get("vault_binding_id") or COMPATIBILITY_BINDING_ID
                            ),
                        ):
                            errors_total += 1
                            continue
                        # Below the poison threshold: treat as transient and re-raise so
                        # the supervised worker restarts and retries (at-least-once).
                        raise

                    acknowledged = ack_outbox(message["id"])
                    if guarded and not acknowledged:
                        raise SingletonEffectBlocked("singleton effect acknowledgement was not recorded")
                    if guarded:
                        processed_total += 1
                        WORKER_PROCESSED.inc()
                        processed_by_event[topic] = processed_by_event.get(topic, 0) + 1
                        last_processed[topic] = time.time()
        except SingletonEffectBlocked as exc:
            logger.error("%s", exc)
            handled_row = False
            singleton_blocked = True
        except Exception:
            errors_total += 1
            logger.exception("worker loop failed")
            raise

        now = time.time()
        if now - last_heartbeat >= heartbeat_interval:
            write_worker_heartbeat(
                path=heartbeat_path,
                ticks_total=ticks_total,
                errors_total=errors_total,
                processed_total=processed_total,
                processed_by_event=processed_by_event,
                last_processed=last_processed,
                outbox_path=outbox_path,
                status=(
                    "background_lifecycle_failed"
                    if lifecycle_blocked
                    else "singleton_reconciliation_required"
                    if singleton_blocked
                    else "blocked_pending_mvr06"
                    if binding_blocked_pending
                    else "running"
                ),
                binding_blocked_pending=binding_blocked_pending,
                now=now,
            )
            last_heartbeat = now

        if log_heartbeat_interval is not None and now - last_log >= log_heartbeat_interval:
            logger.info(
                "worker heartbeat ticks_total=%s processed_total=%s errors_total=%s",
                ticks_total,
                processed_total,
                errors_total,
            )
            last_log = now

        if stop_after_ticks is not None and ticks_total >= stop_after_ticks:
            break

        idle_ticks = 0 if handled_row else idle_ticks + 1
        time.sleep(_idle_backoff_sleep(interval, idle_ticks, idle_max_sleep))


class _EventDedup:
    def __init__(self) -> None:
        self._seen: set[str] = set()

    def seen(self, event_id: str) -> bool:
        if not event_id:
            return False
        if event_id in self._seen:
            return True
        self._seen.add(event_id)
        if len(self._seen) > 2048:
            self._seen = set(list(self._seen)[-1024:])
        return False


_EVENT_DEDUP = _EventDedup()


if __name__ == "__main__":
    # Older pinned Compose roots still launch this module. Replace the process
    # so signals reach the canonical worker and only the CLI composes handlers.
    os.execv(sys.executable, [sys.executable, "-m", "app.cli.outbox_worker", *sys.argv[1:]])
